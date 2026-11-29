"""Application service for accounts, sync orchestration and journal analytics."""

from __future__ import annotations

import os
import re
import uuid
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from .calculations import (
    analytics_breakdown,
    as_utc,
    calendar_summary,
    calendar_summary_from_trades,
    deal_net_pnl,
    performance_curve_points,
    performance_stats,
    performance_stats_from_trades,
    reconstruct_positions,
    validate_timezone,
)
from .entitlements import can_add_trading_account, resolve_entitlements
from .billing import reconcile_trading_access
from .brokers import (
    broker_identity,
    broker_name_from_server,
    build_broker_catalog,
    server_identity,
)
from .security import CredentialCipher, EncryptedCredential
from .copy_ownership import reserved_account_ids
from .reliability import (record_failure, clear_failures, normalize_diagnostic,
                          enqueue_integrity_repairs, resolve_covered_reports)


ACCOUNT_STATUSES = {
    "CONNECTED", "SYNCING", "SYNCED", "AUTH_ERROR", "BROKER_UNAVAILABLE",
    "TERMINAL_ERROR", "SYNC_ERROR", "DISCONNECTED", "ACCESS_EXPIRED", "PENDING_VERIFICATION",
}
PUBLIC_ACCOUNT_FIELDS = (
    "id", "provider", "platform", "display_name", "login_masked", "broker",
    "server", "currency", "account_type", "balance", "equity", "margin", "free_margin",
    "leverage", "access_mode", "status", "sync_status", "last_sync_at",
    "last_successful_sync_at", "last_error_code", "last_error_message", "created_at",
    "active_imported_deals",
)

ACTIVE_JOB_STATUSES = ("PENDING", "LEASED", "RUNNING", "RETRY")
RETRY_DELAYS_SECONDS = (30, 120, 300, 900, 3600)


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else None


def _float(value):
    return float(value) if value is not None else None


def _safe_decimal(value, *, minimum=None, maximum=None) -> Decimal:
    try:
        number = Decimal(str(value or 0))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("numeric value is invalid") from exc
    if not number.is_finite() or (minimum is not None and number < minimum) or (
        maximum is not None and number > maximum
    ):
        raise ValueError("numeric value is outside accepted limits")
    return number


class JournalService:
    def __init__(self, get_conn, get_member, logger):
        self.get_conn = get_conn
        self.get_member = get_member
        self.logger = logger
        self.sync_interval_seconds = max(60, int(os.environ.get("MT5_SYNC_INTERVAL_SECONDS", "300")))
        self.telemetry_interval_seconds = max(
            30, int(os.environ.get("MT5_TELEMETRY_INTERVAL_SECONDS", "60"))
        )
        self.telemetry_batch_size = max(
            1, min(100, int(os.environ.get("MT5_TELEMETRY_BATCH_SIZE", "50")))
        )
        self.sync_overlap_seconds = max(0, int(os.environ.get("MT5_SYNC_OVERLAP_SECONDS", "900")))
        self.manual_cooldown_seconds = max(30, int(os.environ.get("MT5_MANUAL_SYNC_COOLDOWN_SECONDS", "60")))
        self.daily_reconciliation_days = max(1, int(os.environ.get("MT5_DAILY_RECONCILIATION_DAYS", "7")))
        self.weekly_reconciliation_days = max(
            self.daily_reconciliation_days,
            int(os.environ.get("MT5_WEEKLY_RECONCILIATION_DAYS", "90")),
        )
        self.incremental_max_lookback_seconds = max(
            self.sync_overlap_seconds,
            int(os.environ.get("MT5_INCREMENTAL_MAX_LOOKBACK_SECONDS", "86400")),
        )
        self.manual_reconciliation_days = max(
            self.daily_reconciliation_days,
            int(os.environ.get("MT5_MANUAL_RECONCILIATION_DAYS", str(self.weekly_reconciliation_days))),
        )
        self.lease_seconds = max(60, int(os.environ.get("MT5_JOB_LEASE_SECONDS", "300")))
        self.auth_failure_threshold = max(
            2, int(os.environ.get("MT5_AUTH_FAILURE_THRESHOLD", "3"))
        )
        self.auth_recovery_window_hours = max(
            1, int(os.environ.get("MT5_AUTH_RECOVERY_WINDOW_HOURS", "168"))
        )

    def _cipher(self) -> CredentialCipher:
        return CredentialCipher.from_environment()

    @staticmethod
    def _credential_aad(account_id: int, user_id: str) -> str:
        return f"trading-account:{account_id}:{user_id}"

    def profile(self, user_id: str) -> dict:
        conn = self.get_conn()
        try:
            rows = conn.run(
                "SELECT timezone,onboarding_completed_at FROM trading_profiles WHERE user_id=:user_id",
                user_id=user_id,
            )
            if rows:
                return {"timezone": rows[0][0], "onboarding_completed_at": rows[0][1]}
            conn.run("INSERT INTO trading_profiles (user_id) VALUES (:user_id) ON CONFLICT DO NOTHING", user_id=user_id)
            return {"timezone": "Europe/Paris", "onboarding_completed_at": None}
        finally:
            conn.close()

    def update_timezone(self, user_id: str, timezone_name: str) -> dict:
        try:
            timezone_name = validate_timezone(timezone_name)
        except ValueError as exc:
            raise ValueError("Fuseau horaire invalide.") from exc
        conn = self.get_conn()
        try:
            conn.run("""INSERT INTO trading_profiles (user_id,timezone)
                VALUES (:user_id,:timezone) ON CONFLICT (user_id) DO UPDATE SET
                timezone=:timezone,updated_at=NOW()""", user_id=user_id, timezone=timezone_name)
        finally:
            conn.close()
        return {"timezone": timezone_name}

    def entitlements(self, user_id: str) -> dict:
        conn = self.get_conn()
        try:
            rows = conn.run("""SELECT plan,subscription_status,current_period_end
                FROM trading_subscriptions WHERE user_id=:user_id""", user_id=user_id)
            subscription = (
                {"plan": rows[0][0], "subscription_status": rows[0][1], "current_period_end": rows[0][2]}
                if rows else None
            )
        finally:
            conn.close()
        return resolve_entitlements(subscription, self.get_member(user_id)).as_dict()

    def require_access(self, user_id: str) -> dict:
        entitlements = self.entitlements(user_id)
        if not entitlements["allowed"]:
            raise PermissionError(
                "Votre Journal n’est plus actif. Continuez avec Bectanse Journal pour retrouver vos données."
            )
        return entitlements

    def reconcile_access_states(self) -> dict:
        """Backup sweep for expired/restored access if a Stripe webhook is delayed."""
        conn = self.get_conn()
        try:
            users = [str(row[0]) for row in conn.run(
                "SELECT DISTINCT user_id FROM trading_accounts ORDER BY user_id"
            )]
        finally:
            conn.close()
        suspended = restored = queued = errors = 0
        for user_id in users:
            conn = self.get_conn()
            try:
                conn.run("BEGIN")
                result = reconcile_trading_access(conn, user_id)
                conn.run("COMMIT")
                suspended += int(result.get("suspended_accounts", 0))
                restored += int(result.get("restored_accounts", 0))
                queued += int(result.get("queued_jobs", 0))
            except Exception as error:
                errors += 1
                try:
                    conn.run("ROLLBACK")
                except Exception:
                    pass
                self.logger.error("Journal access reconciliation %s: %s", user_id, error)
            finally:
                conn.close()
        return {"users": len(users), "suspended": suspended, "restored": restored,
                "queued": queued, "errors": errors}

    @staticmethod
    def _serialize_account(row: tuple) -> dict:
        result = dict(zip(PUBLIC_ACCOUNT_FIELDS, row))
        for key in ("balance", "equity", "margin", "free_margin"):
            result[key] = _float(result[key])
        for key in ("last_sync_at", "last_successful_sync_at", "created_at"):
            result[key] = _iso(result[key])
        return result

    def list_accounts(self, user_id: str, max_accounts: int | None = None) -> list[dict]:
        conn = self.get_conn()
        try:
            account_fields = ",".join(f"a.{field}" for field in PUBLIC_ACCOUNT_FIELDS[:-1])
            rows = conn.run(f"""SELECT {account_fields},COALESCE((SELECT j.imported_deals
                FROM trading_sync_jobs j WHERE j.trading_account_id=a.id
                ORDER BY j.created_at DESC LIMIT 1),0) AS active_imported_deals
                FROM trading_accounts a WHERE a.user_id=:user_id
                AND a.status NOT IN ('DISCONNECTED','ACCESS_EXPIRED')
                ORDER BY a.created_at,a.id""", user_id=user_id)
            if max_accounts is not None:
                rows = rows[:max(0, int(max_accounts))]
            return [self._serialize_account(row) for row in rows]
        finally:
            conn.close()

    def get_account(self, user_id: str, account_id: int, max_accounts: int | None = None) -> dict | None:
        if max_accounts is not None:
            return next((account for account in self.list_accounts(user_id, max_accounts)
                         if int(account["id"]) == int(account_id)), None)
        conn = self.get_conn()
        try:
            account_fields = ",".join(f"a.{field}" for field in PUBLIC_ACCOUNT_FIELDS[:-1])
            rows = conn.run(f"""SELECT {account_fields},COALESCE((SELECT j.imported_deals
                FROM trading_sync_jobs j WHERE j.trading_account_id=a.id
                ORDER BY j.created_at DESC LIMIT 1),0) AS active_imported_deals
                FROM trading_accounts a WHERE a.id=:id AND a.user_id=:user_id""", id=account_id, user_id=user_id)
            return self._serialize_account(rows[0]) if rows else None
        finally:
            conn.close()

    def broker_catalog(self) -> list[dict]:
        conn = self.get_conn()
        try:
            rows = conn.run("""SELECT DISTINCT broker,server FROM trading_accounts
                WHERE server<>'' AND last_successful_sync_at IS NOT NULL
                ORDER BY broker,server""")
            return build_broker_catalog(rows)
        finally:
            conn.close()

    def create_account(self, user_id: str, payload: dict, *, admin_actor: str | None = None, managed_name: str | None = None) -> dict:
        platform = str(payload.get("platform") or "MT5").upper().strip()
        if platform != "MT5":
            raise ValueError("MetaTrader 5 est la seule plateforme disponible en V1.")
        login = re.sub(r"\s+", "", str(payload.get("login") or ""))
        server = str(payload.get("server") or "").strip()
        broker = str(payload.get("broker") or "").strip()[:80] or broker_name_from_server(server)
        if any(character in broker for character in "\r\n\x00"):
            broker = broker_name_from_server(server)
        password = str(payload.get("password") or "")
        display_name = str(payload.get("display_name") or "").strip()[:80]
        if not re.fullmatch(r"[0-9]{3,20}", login):
            raise ValueError("Vérifiez votre numéro de compte MetaTrader.")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._\-/]{1,118}[A-Za-z0-9]", server):
            raise ValueError("Le serveur MetaTrader indiqué n’est pas valide.")
        if len(password) < 4 or len(password) > 256:
            raise ValueError("Le mot de passe MT5 n’est pas valide.")

        if managed_name is not None:
            if not admin_actor or not isinstance(managed_name, str) or not 1 <= len(managed_name.strip()) <= 80 or any(ord(c) < 32 for c in managed_name):
                raise ValueError("Nom du dossier requis (80 caractères maximum).")
            user_id = 'ADM-TRADING-' + uuid.uuid4().hex.upper()
            member = dict(code=user_id, access_level='admin_trading', actif=True)
        else:
            member = self.get_member(user_id) or {}
        conn = self.get_conn()
        try:
            conn.run("BEGIN")
            if managed_name is not None:
                # Serialize duplicate identities across simultaneous admin submissions.
                conn.run("SELECT pg_advisory_xact_lock(hashtext(:identity))", identity=server.lower() + ':' + login)
                if conn.run("SELECT 1 FROM trading_accounts WHERE provider='MT5' AND LOWER(server)=LOWER(:server) AND login=:login", server=server, login=login):
                    raise ValueError("Ce compte de trading est déjà enregistré.")
                conn.run("""INSERT INTO members(code,nom,email,capital,params,historique,actif,copy_actif,access_level)
                    VALUES(:code,:name,'',0,'{}','[]',TRUE,FALSE,'admin_trading')""", code=user_id, name=managed_name.strip())
            if admin_actor:
                # Serialize assisted registration with assignment; never overwrite credentials
                # or change the identity of an already configured copy account.
                conn.run("SELECT code FROM members WHERE code=:code FOR UPDATE", code=user_id)
                if conn.run("SELECT 1 FROM copy_configurations WHERE member_code=:code LIMIT 1", code=user_id):
                    raise ValueError("Un compte de copie est déjà rattaché. Sélectionnez le compte existant.")
            count = int(conn.run("SELECT COUNT(*) FROM trading_accounts WHERE user_id=:user_id AND status<>'DISCONNECTED'", user_id=user_id)[0][0])
            subscription_rows = conn.run("SELECT plan,subscription_status,current_period_end FROM trading_subscriptions WHERE user_id=:user_id", user_id=user_id)
            subscription = (
                {"plan": subscription_rows[0][0], "subscription_status": subscription_rows[0][1], "current_period_end": subscription_rows[0][2]}
                if subscription_rows else None
            )
            entitlements = resolve_entitlements(subscription, member)
            if not entitlements.allowed:
                conn.run("ROLLBACK")
                raise PermissionError("Un abonnement Journal actif ou une adhésion Académie est requis.")
            conn.run('SELECT code FROM members WHERE code=:code FOR UPDATE',code=user_id)
            requested_server = server
            reused_verified_server = False
            existing = conn.run("""SELECT id FROM trading_accounts
                WHERE user_id=:user_id AND provider='MT5' AND server=:server AND login=:login""",
                user_id=user_id, server=server, login=login)
            if not existing:
                # Prefer the last server that actually synchronized for this
                # broker/login.  Broker legal names and catalog brand names are
                # often different; creating a second empty account in that case
                # made a valid MT5 login look undetectable.
                previous = conn.run("""SELECT id,broker,server FROM trading_accounts
                    WHERE user_id=:user_id AND provider='MT5' AND login=:login
                    AND last_successful_sync_at IS NOT NULL
                    ORDER BY last_successful_sync_at DESC,id DESC""",
                    user_id=user_id, login=login)
                matched = next((row for row in previous
                                if broker_identity(row[1] or row[2]) == broker_identity(broker)), None)
                if matched:
                    existing = [(matched[0],)]
                    broker = str(matched[1] or broker)[:80]
                    server = str(matched[2])
                    reused_verified_server = server.casefold() != requested_server.casefold()
            if not existing:
                # A never-synchronized retry for the same broker/login replaces
                # the empty attempt instead of consuming another account slot.
                empty_attempts = conn.run("""SELECT a.id,a.broker,a.server
                    FROM trading_accounts a WHERE a.user_id=:user_id
                    AND a.provider='MT5' AND a.login=:login
                    AND a.last_successful_sync_at IS NULL
                    AND NOT EXISTS (SELECT 1 FROM trading_deals d
                        WHERE d.trading_account_id=a.id)
                    ORDER BY a.created_at DESC,a.id DESC""",
                    user_id=user_id, login=login)
                matched = next((row for row in empty_attempts
                                if broker_identity(row[1] or row[2]) == broker_identity(broker)), None)
                if matched:
                    existing = [(matched[0],)]
            if not existing and not can_add_trading_account(entitlements, count):
                conn.run("ROLLBACK")
                raise PermissionError("Votre formule a atteint sa limite de comptes connectés.")
            if existing and admin_actor:
                raise ValueError("Ce compte est déjà enregistré. Sélectionnez-le dans la liste des comptes du membre.")
            if existing:
                account_id = int(existing[0][0])
                conn.run("""UPDATE trading_accounts SET display_name=:display_name,broker=:broker,
                    server=:server,status='PENDING_VERIFICATION',
                    sync_status='PENDING',last_error_code='',last_error_message='',updated_at=NOW()
                    WHERE id=:id AND user_id=:user_id""", id=account_id, user_id=user_id,
                    display_name=display_name, broker=broker, server=server)
                conn.run("""UPDATE trading_sync_jobs SET status='CANCELLED',completed_at=NOW(),
                    finished_at=NOW(),last_error_code='SUPERSEDED',
                    last_error_message='Remplacée par une nouvelle connexion.'
                    WHERE trading_account_id=:account_id AND status IN ('PENDING','RETRY')""",
                    account_id=account_id)
            else:
                inserted = conn.run("""INSERT INTO trading_accounts
                    (user_id,provider,platform,display_name,login,login_masked,broker,server,status,sync_status)
                    VALUES (:user_id,'MT5','MT5',:display_name,:login,:masked,:broker,:server,'PENDING_VERIFICATION','PENDING')
                    RETURNING id""", user_id=user_id, display_name=display_name, login=login,
                    masked="••••" + login[-4:], broker=broker, server=server)
                account_id = int(inserted[0][0])
            encrypted = self._cipher().encrypt(password, self._credential_aad(account_id, user_id))
            key_version = max(1, int(os.environ.get("MT5_CREDENTIAL_KEY_VERSION", "1")))
            conn.run("""INSERT INTO trading_credentials
                (trading_account_id,encrypted_password,nonce,auth_tag,key_version)
                VALUES (:account_id,:ciphertext,:nonce,:tag,:key_version)
                ON CONFLICT (trading_account_id) DO UPDATE SET
                encrypted_password=EXCLUDED.encrypted_password,nonce=EXCLUDED.nonce,
                auth_tag=EXCLUDED.auth_tag,key_version=EXCLUDED.key_version,updated_at=NOW()""",
                account_id=account_id, ciphertext=encrypted.ciphertext, nonce=encrypted.nonce,
                tag=encrypted.tag, key_version=key_version)
            conn.run("""UPDATE trading_accounts SET status='PENDING_VERIFICATION',access_mode='PENDING',
                sync_status='PENDING',updated_at=NOW() WHERE id=:id""", id=account_id)
            if managed_name is not None:
                from copy_trading.settings import validate
                from copy_trading.service import digest
                configuration = dict(account_id=account_id, login=login, server=server,
                    settings=validate({}), requested_enabled=False, mode='SIMULATION', master_assignment=None)
                conn.run("""INSERT INTO copy_configurations(member_code,version,account_id,payload,digest,status)
                    VALUES(:code,1,:account,CAST(:payload AS JSONB),:digest,'PENDING')""",
                    code=user_id, account=account_id, payload=json.dumps(configuration), digest=digest(configuration))
                conn.run("INSERT INTO copy_admin_controls(member_code,version,decision) VALUES(:code,1,'PAUSED')", code=user_id)
                conn.run("INSERT INTO copy_admin_events(action,target,actor) VALUES('MANUAL_ACCOUNT_CREATED',:code,:actor)", code=user_id, actor=admin_actor)
            from copy_trading.credential_reconnect import wake as wake_copier
            wake_copier(conn,user_id,account_id)
            job_id = self._enqueue(conn, account_id, "FULL_HISTORY_SYNC", priority=100)
            self._audit(conn, user_id, account_id, "ACCOUNT_CONNECTED", {
                "provider": "MT5", "server": server,
                "requested_server": requested_server,
                "reused_verified_server": reused_verified_server,
            })
            self._audit(conn, user_id, account_id, "CREDENTIAL_UPDATED", {"key_version": key_version})
            if admin_actor:
                self._audit(conn, user_id, account_id, "ADMIN_ACCOUNT_REGISTERED", {"actor": admin_actor})
            conn.run("COMMIT")
        except Exception:
            try:
                conn.run("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()
        account = self.get_account(user_id, account_id)
        if managed_name is not None:
            account["managed_code"] = user_id
        account["sync_job_id"] = job_id
        account["entitlements"] = entitlements.as_dict()
        return account

    @staticmethod
    def _audit(conn, user_id: str, account_id: int | None, action: str, metadata: dict | None = None) -> None:
        import json
        conn.run("""INSERT INTO trading_audit_logs
            (user_id,trading_account_id,action,metadata) VALUES (:user_id,:account_id,:action,CAST(:metadata AS jsonb))""",
            user_id=str(user_id or "")[:100], account_id=account_id, action=action[:80],
            metadata=json.dumps(metadata or {}, separators=(",", ":")))

    def _enqueue(self, conn, account_id: int, job_type: str, priority: int = 10,
                 range_from=None, range_to=None) -> str:
        if account_id in reserved_account_ids():
            return ""
        job_id = str(uuid.uuid4())
        inserted = conn.run("""INSERT INTO trading_sync_jobs
            (id,trading_account_id,job_type,status,priority,range_from,range_to)
            VALUES (:id,:account_id,:job_type,'PENDING',:priority,:range_from,:range_to)
            ON CONFLICT DO NOTHING RETURNING id""", id=job_id, account_id=account_id,
            job_type=job_type, priority=priority, range_from=range_from, range_to=range_to)
        return str(inserted[0][0]) if inserted else ""

    def request_sync(self, user_id: str, account_id: int) -> dict:
        self.require_access(user_id)
        conn = self.get_conn()
        try:
            conn.run("BEGIN")
            rows = conn.run("""SELECT status,last_manual_sync_at,account_type FROM trading_accounts
                WHERE id=:id AND user_id=:user_id FOR UPDATE""", id=account_id, user_id=user_id)
            if not rows:
                conn.run("ROLLBACK")
                raise LookupError("Compte introuvable.")
            if rows[0][0] == "DISCONNECTED":
                conn.run("ROLLBACK")
                raise ValueError("Reconnectez le compte avant de le synchroniser.")
            last_manual = rows[0][1]
            # Copy-owned terminals are excluded from the Journal worker pool.
            # Keep a manual request a truthful no-op too: do not mark the
            # account pending or advance its cooldown when no Journal job can
            # be queued for it.
            if account_id in reserved_account_ids():
                conn.run("ROLLBACK")
                return {"queued": False, "reason": "ACCOUNT_RESERVED", "cooldown_seconds": None}
            review_member_code = str(os.environ.get("APPLE_APP_REVIEW_MEMBER_CODE") or "").strip().upper()
            if (review_member_code and str(user_id).strip().upper() == review_member_code
                    and str(rows[0][2] or "").strip().upper() == "DEMO"):
                conn.run("""UPDATE trading_accounts SET status='SYNCED',sync_status='SYNCED',
                    last_manual_sync_at=NOW(),last_sync_at=NOW(),last_successful_sync_at=NOW(),
                    last_error_code='',last_error_message='',updated_at=NOW() WHERE id=:id""",
                    id=account_id)
                self._audit(conn, user_id, account_id, "APP_REVIEW_DEMO_SYNC", {"verified_demo": True})
                conn.run("COMMIT")
                return {
                    "queued": True,
                    "job_id": "",
                    "cooldown_seconds": self.manual_cooldown_seconds,
                    "demo": True,
                }
            if last_manual and datetime.now(timezone.utc) - as_utc(last_manual) < timedelta(seconds=self.manual_cooldown_seconds):
                remaining = self.manual_cooldown_seconds - int((datetime.now(timezone.utc) - as_utc(last_manual)).total_seconds())
                conn.run("ROLLBACK")
                return {"queued": False, "cooldown_seconds": max(1, remaining)}
            # A manual refresh is an authoritative reconciliation, not just a
            # short incremental cursor. This repairs delayed MT5 history legs
            # immediately instead of permanently skipping them.
            job_id = self._enqueue(
                conn, account_id, "MANUAL", priority=80,
                range_from=datetime.now(timezone.utc) - timedelta(days=self.manual_reconciliation_days),
            )
            if not job_id:
                # A concurrent active job can win the unique index. Do not
                # claim a new request was queued or alter account freshness.
                conn.run("ROLLBACK")
                return {"queued": False, "reason": "SYNC_ALREADY_ACTIVE", "cooldown_seconds": None}
            conn.run("UPDATE trading_accounts SET last_manual_sync_at=NOW(),sync_status='PENDING',updated_at=NOW() WHERE id=:id", id=account_id)
            self._audit(conn, user_id, account_id, "MANUAL_SYNC_REQUESTED", {"queued": True})
            conn.run("COMMIT")
            return {"queued": True, "job_id": job_id, "cooldown_seconds": self.manual_cooldown_seconds}
        except Exception:
            try: conn.run("ROLLBACK")
            except Exception: pass
            raise
        finally:
            conn.close()

    def disconnect_account(self, user_id: str, account_id: int, delete_data: bool) -> bool:
        conn = self.get_conn()
        try:
            conn.run("BEGIN")
            # Same member lock as copy reservations: revocation is serialized.
            conn.run("SELECT code FROM members WHERE code=:m FOR UPDATE",m=user_id)
            owned=conn.run("SELECT 1 FROM trading_accounts WHERE id=:a AND user_id=:m",a=account_id,m=user_id)
            if not owned:
                conn.run("COMMIT")
                return False
            installed=conn.run("SELECT to_regclass('copy_real_controls')")[0][0]
            if installed:
                linked=conn.run("SELECT 1 FROM copy_configurations WHERE member_code=:m AND account_id=:a LIMIT 1",m=user_id,a=account_id)
                if linked and delete_data:
                    raise ValueError("Ce compte possède un historique de copie. Déconnectez-le pour conserver les preuves et les positions.")
                conn.run("""UPDATE copy_real_controls SET desired='STOPPED',revision=revision+1,
                    confirmed='REQUEST_RECEIVED',confirmed_at=NULL,activation_confirmed_at=NULL,
                    activation_started_at=NULL
                    WHERE member_code=:m AND account_id=:a
                      AND (desired<>'STOPPED' OR activation_confirmed_at IS NOT NULL)""",m=user_id,a=account_id)
                conn.run("""UPDATE copy_admin_controls SET decision='PAUSED',updated_at=NOW()
                    WHERE member_code=:m AND EXISTS(SELECT 1 FROM copy_configurations
                    WHERE member_code=:m AND account_id=:a AND version=copy_admin_controls.version)""",m=user_id,a=account_id)
            if delete_data:
                self._audit(conn, user_id, account_id, "ACCOUNT_DATA_DELETED")
                rows = conn.run("DELETE FROM trading_accounts WHERE id=:id AND user_id=:user_id RETURNING id", id=account_id, user_id=user_id)
            else:
                rows = conn.run("""UPDATE trading_accounts SET status='DISCONNECTED',sync_status='DISCONNECTED',
                    updated_at=NOW() WHERE id=:id AND user_id=:user_id RETURNING id""",
                    id=account_id, user_id=user_id)
                if rows:
                    conn.run("DELETE FROM trading_credentials WHERE trading_account_id=:id", id=account_id)
                    self._audit(conn, user_id, account_id, "ACCOUNT_DISCONNECTED")
            conn.run("COMMIT")
            return bool(rows)
        except Exception:
            conn.run("ROLLBACK")
            raise
        finally:
            conn.close()

    def enqueue_due_accounts(self) -> int:
        conn = self.get_conn()
        try:
            conn.run("""UPDATE trading_workers SET status='OFFLINE',current_job_id='',updated_at=NOW()
                WHERE last_seen_at<NOW()-INTERVAL '90 seconds' AND status<>'OFFLINE'""")
            # A single MT5 -6 can be a transient terminal/session failure.  It
            # must not permanently freeze an account that synchronized moments
            # earlier.  Re-open recent accounts until the configured number of
            # consecutive authentication failures has actually been observed.
            conn.run("""UPDATE trading_accounts a SET status='SYNC_ERROR',sync_status='RETRYING',
                last_error_message='Reconnexion automatique en cours.',updated_at=NOW()
                WHERE a.status='AUTH_ERROR' AND a.last_successful_sync_at IS NOT NULL
                AND a.last_successful_sync_at>NOW()-(:hours*INTERVAL '1 hour')
                AND (SELECT COUNT(*) FROM trading_sync_events e
                    WHERE e.trading_account_id=a.id AND e.event_name='sync_failed'
                    AND e.error_code='AUTH_ERROR'
                    AND e.created_at>a.last_successful_sync_at)<:threshold""",
                hours=self.auth_recovery_window_hours,
                threshold=self.auth_failure_threshold)
            conn.run("""UPDATE trading_sync_jobs SET status='RETRY',worker_id='',instance_id='',
                locked_at=NULL,heartbeat_at=NULL,lease_expires_at=NULL,not_before=NOW(),
                last_error_code='WORKER_TIMEOUT',last_error_message='Lease expiré; relance automatique.'
                WHERE status IN ('LEASED','RUNNING') AND (
                    lease_expires_at<NOW() OR (
                        heartbeat_at<NOW()-INTERVAL '90 seconds' AND NOT EXISTS (
                            SELECT 1 FROM trading_workers w
                            WHERE w.current_job_id=trading_sync_jobs.id
                            AND w.last_seen_at>NOW()-INTERVAL '90 seconds')))
                """)
            conn.run("""UPDATE trading_sync_jobs j SET status='CANCELLED',completed_at=NOW(),
                finished_at=NOW(),last_error_code='ACCOUNT_BLOCKED',
                last_error_message='Connexion suspendue jusqu’à la mise à jour des identifiants.'
                FROM trading_accounts a WHERE a.id=j.trading_account_id
                AND a.status IN ('DISCONNECTED','ACCESS_EXPIRED','AUTH_ERROR')
                AND j.status IN ('PENDING','RETRY')""")
            telemetry_ready = bool(conn.run("""SELECT 1 FROM trading_workers
                WHERE version ~ '^[0-9]+[.][0-9]+[.][0-9]+$'
                AND (CAST(split_part(version,'.',1) AS INTEGER)>1 OR
                     (CAST(split_part(version,'.',1) AS INTEGER)=1 AND
                      CAST(split_part(version,'.',2) AS INTEGER)>=2))
                AND last_seen_at>NOW()-INTERVAL '90 seconds' LIMIT 1"""))
            if not telemetry_ready:
                # A telemetry job must never prevent legacy workers from processing
                # the normal history queue while a worker upgrade is in progress.
                conn.run("""UPDATE trading_sync_jobs SET status='CANCELLED',completed_at=NOW(),
                    finished_at=NOW(),last_error_code='WORKER_VERSION_UNSUPPORTED',
                    last_error_message='Télémétrie suspendue jusqu’au worker 1.2.'
                    WHERE job_type='TELEMETRY' AND status IN ('PENDING','RETRY')""")
            created = enqueue_integrity_repairs(conn, self._enqueue)
            due = conn.run("""SELECT a.id,a.last_reconciliation_at,a.last_deep_reconciliation_at
                FROM trading_accounts a JOIN trading_credentials c ON c.trading_account_id=a.id
                WHERE a.status NOT IN ('DISCONNECTED','ACCESS_EXPIRED','AUTH_ERROR')
                AND NOT EXISTS (SELECT 1 FROM trading_account_retry_state r
                    WHERE r.trading_account_id=a.id AND r.next_attempt_at>NOW())
                AND (a.last_successful_sync_at IS NULL
                     OR a.last_successful_sync_at < NOW() - (:seconds * INTERVAL '1 second')
                     OR a.last_reconciliation_at IS NULL OR a.last_reconciliation_at < NOW()-INTERVAL '1 day'
                     OR a.last_deep_reconciliation_at IS NULL OR a.last_deep_reconciliation_at < NOW()-INTERVAL '7 days')
                AND NOT EXISTS (SELECT 1 FROM trading_sync_jobs j
                    WHERE j.trading_account_id=a.id AND j.status IN ('PENDING','LEASED','RUNNING','RETRY'))""",
                seconds=self.sync_interval_seconds)
            now = datetime.now(timezone.utc)
            for account_id, last_reconciliation, last_deep in due:
                if not last_deep or now - as_utc(last_deep) >= timedelta(days=7):
                    job_type, priority = "WEEKLY_RECONCILIATION", 60
                elif not last_reconciliation or now - as_utc(last_reconciliation) >= timedelta(days=1):
                    job_type, priority = "DAILY_RECONCILIATION", 50
                else:
                    job_type, priority = "INCREMENTAL", 10
                if self._enqueue(conn, int(account_id), job_type, priority=priority):
                    created += 1
            if telemetry_ready:
                telemetry_due = conn.run("""SELECT a.id
                    FROM trading_accounts a JOIN trading_credentials c ON c.trading_account_id=a.id
                    WHERE a.status NOT IN ('DISCONNECTED','ACCESS_EXPIRED','AUTH_ERROR')
                AND NOT EXISTS (SELECT 1 FROM trading_account_retry_state r
                    WHERE r.trading_account_id=a.id AND r.next_attempt_at>NOW())
                    AND (a.last_telemetry_at IS NULL OR
                         a.last_telemetry_at < NOW() - (:seconds * INTERVAL '1 second'))
                    AND NOT EXISTS (SELECT 1 FROM trading_sync_jobs j
                        WHERE j.trading_account_id=a.id AND j.status IN ('PENDING','LEASED','RUNNING','RETRY'))
                    ORDER BY a.last_telemetry_at NULLS FIRST,a.id LIMIT :batch_size""",
                    seconds=self.telemetry_interval_seconds, batch_size=self.telemetry_batch_size)
                for (account_id,) in telemetry_due:
                    if self._enqueue(conn, int(account_id), "TELEMETRY", priority=30):
                        created += 1
            return created
        finally:
            conn.close()

    def reliability_cycle(self) -> dict:
        """Repair recoverable MT5 state and persist one operational health check.

        The cycle is deliberately idempotent: Railway can run it again after a
        process restart, and a future second web instance cannot create duplicate
        active jobs because the queue also has a database uniqueness constraint.
        """
        actions = {
            "workers_offlined": 0,
            "leases_requeued": 0,
            "jobs_exhausted": 0,
            "workers_released": 0,
            "runs_closed": 0,
            "circuits_closed": 0,
            "jobs_queued": 0,
        }
        conn = self.get_conn()
        acquired = True
        try:
            conn.run("BEGIN")
            lock_rows = conn.run("SELECT pg_try_advisory_xact_lock(731945201)")
            acquired = bool(lock_rows and lock_rows[0][0])
            if not acquired:
                conn.run("ROLLBACK")
                return {"status": "skipped", "reason": "monitor_already_running", "actions": actions}

            actions["workers_offlined"] = len(conn.run("""UPDATE trading_workers
                SET status='OFFLINE',current_job_id='',updated_at=NOW()
                WHERE last_seen_at<NOW()-INTERVAL '90 seconds' AND status<>'OFFLINE'
                RETURNING worker_id"""))
            expired = conn.run("""UPDATE trading_sync_jobs SET status='RETRY',worker_id='',instance_id='',
                locked_at=NULL,heartbeat_at=NULL,lease_expires_at=NULL,not_before=NOW(),
                last_error_code='WORKER_TIMEOUT',last_error_message='Lease expiré; relance automatique.'
                WHERE status IN ('LEASED','RUNNING') AND (
                    lease_expires_at<NOW() OR (
                        heartbeat_at<NOW()-INTERVAL '90 seconds' AND NOT EXISTS (
                            SELECT 1 FROM trading_workers w
                            WHERE w.current_job_id=trading_sync_jobs.id
                            AND w.last_seen_at>NOW()-INTERVAL '90 seconds')))
                RETURNING id""")
            actions["leases_requeued"] = len(expired)
            exhausted = conn.run("""UPDATE trading_sync_jobs
                SET status='DEAD',completed_at=NOW(),finished_at=NOW(),
                    worker_id='',instance_id='',locked_at=NULL,heartbeat_at=NULL,
                    lease_expires_at=NULL,
                    last_error_code=COALESCE(NULLIF(last_error_code,''),'MAX_ATTEMPTS'),
                    last_error_message=COALESCE(NULLIF(last_error_message,''),
                        'Nombre maximal de tentatives atteint.')
                WHERE status IN ('PENDING','RETRY') AND attempts>=max_attempts
                RETURNING id,trading_account_id""")
            actions["jobs_exhausted"] = len(exhausted)
            for _, exhausted_account_id in exhausted:
                record_failure(conn, int(exhausted_account_id), "WORKER_TIMEOUT")
            actions["runs_closed"] = len(conn.run("""UPDATE trading_sync_runs r
                SET status='FAILED',error_code='WORKER_TIMEOUT',finished_at=NOW()
                WHERE r.status='RUNNING' AND NOT EXISTS (
                    SELECT 1 FROM trading_sync_jobs j WHERE j.id=r.sync_job_id
                    AND j.status IN ('LEASED','RUNNING')) RETURNING r.id"""))
            actions["workers_released"] = len(conn.run("""UPDATE trading_workers w
                SET status='ONLINE',current_job_id='',updated_at=NOW()
                WHERE w.status='BUSY' AND w.last_seen_at>NOW()-INTERVAL '90 seconds'
                AND NOT EXISTS (SELECT 1 FROM trading_sync_jobs j
                    WHERE j.id=w.current_job_id AND j.status IN ('LEASED','RUNNING'))
                RETURNING w.worker_id"""))
            actions["circuits_closed"] = len(conn.run("""UPDATE trading_server_circuits
                SET failure_count=0,opened_until=NULL,updated_at=NOW()
                WHERE opened_until IS NOT NULL AND opened_until<=NOW()
                RETURNING server"""))
            conn.run("COMMIT")
        except Exception:
            try:
                conn.run("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

        actions["jobs_queued"] = self.enqueue_due_accounts()
        workers = self.worker_health()
        queue = self.queue_health()
        issues = []
        if int(workers["online"]) == 0:
            issues.append("NO_ONLINE_WORKER")
        if queue.get("oldest_pending_seconds") is not None and int(queue["oldest_pending_seconds"]) > max(
            900, self.sync_interval_seconds * 3
        ):
            issues.append("QUEUE_BLOCKED")
        if int(queue["stale_accounts"]) > 0:
            issues.append("STALE_ACCOUNTS")
        if queue.get("integrity_incidents",0):
            issues.append("RECONCILIATION_MISMATCH")
        status = "degraded" if issues else "ok"
        result = {
            "status": status,
            "issues": issues,
            "actions": actions,
            "workers": workers,
            "queue": queue,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

        conn = self.get_conn()
        try:
            conn.run("""INSERT INTO trading_reliability_checks
                (status,online_workers,queue_depth,stale_accounts,actions,details)
                VALUES (:status,:online_workers,:queue_depth,:stale_accounts,
                    CAST(:actions AS JSONB),CAST(:details AS JSONB))""",
                status=status,
                online_workers=int(workers["online"]),
                queue_depth=int(queue["queue_depth"]),
                stale_accounts=int(queue["stale_accounts"]),
                actions=json.dumps(actions, separators=(",", ":")),
                details=json.dumps({"issues": issues, "workers": workers, "queue": queue},
                                   separators=(",", ":"), default=str))
            conn.run("DELETE FROM trading_reliability_checks WHERE created_at<NOW()-INTERVAL '14 days'")
        finally:
            conn.close()
        return result

    def reliability_health(self) -> dict:
        conn = self.get_conn()
        try:
            rows = conn.run("""SELECT status,online_workers,queue_depth,stale_accounts,
                actions,details,created_at FROM trading_reliability_checks
                ORDER BY created_at DESC LIMIT 1""")
        finally:
            conn.close()
        if not rows:
            return {"status": "initializing", "issues": ["NO_MONITOR_CHECK"]}
        status, online, queue_depth, stale, actions, details, checked_at = rows[0]
        if isinstance(actions, str):
            actions = json.loads(actions)
        if isinstance(details, str):
            details = json.loads(details)
        age_seconds = max(0, int((datetime.now(timezone.utc) - as_utc(checked_at)).total_seconds()))
        issues = list((details or {}).get("issues") or [])
        if age_seconds > max(180, self.sync_interval_seconds * 2):
            status = "degraded"
            if "MONITOR_STALE" not in issues:
                issues.append("MONITOR_STALE")
        return {
            "status": status,
            "online_workers": int(online or 0),
            "queue_depth": int(queue_depth or 0),
            "stale_accounts": int(stale or 0),
            "actions": actions or {},
            "issues": issues,
            "checked_at": _iso(checked_at),
            "age_seconds": age_seconds,
        }

    def accept_worker_nonce(self, worker_id: str, nonce: str) -> bool:
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,120}", nonce or ""):
            return False
        conn = self.get_conn()
        try:
            conn.run("DELETE FROM trading_worker_nonces WHERE created_at<NOW()-INTERVAL '10 minutes'")
            rows = conn.run("""INSERT INTO trading_worker_nonces (nonce,worker_id)
                VALUES (:nonce,:worker_id) ON CONFLICT DO NOTHING RETURNING nonce""",
                nonce=nonce, worker_id=worker_id[:100])
            return bool(rows)
        finally:
            conn.close()

    def worker_heartbeat(self, worker_id: str, instance_id: str, payload: dict) -> dict:
        status = str(payload.get("status") or "ONLINE").upper()
        if status not in {"ONLINE", "BUSY", "STOPPING"}:
            raise ValueError("worker status invalid")
        terminal_fingerprint = str(payload.get("terminal_fingerprint") or "")[:128]
        version = str(payload.get("version") or "")[:40]
        current_job_id = str(payload.get("current_job_id") or "")[:100]
        conn = self.get_conn()
        try:
            conn.run("""INSERT INTO trading_workers
                (worker_id,instance_id,status,version,terminal_fingerprint,current_job_id)
                VALUES (:worker_id,:instance_id,:status,:version,:fingerprint,:job_id)
                ON CONFLICT (worker_id) DO UPDATE SET instance_id=EXCLUDED.instance_id,
                status=EXCLUDED.status,version=EXCLUDED.version,
                terminal_fingerprint=EXCLUDED.terminal_fingerprint,
                current_job_id=EXCLUDED.current_job_id,last_seen_at=NOW(),updated_at=NOW()""",
                worker_id=worker_id[:100], instance_id=instance_id[:100], status=status,
                version=version, fingerprint=terminal_fingerprint, job_id=current_job_id)
            return {"accepted": True}
        finally:
            conn.close()

    def worker_health(self) -> dict:
        conn = self.get_conn()
        try:
            workers = conn.run("""SELECT worker_id,instance_id,status,last_seen_at,current_job_id
                FROM trading_workers ORDER BY last_seen_at DESC""")
            queue = conn.run("""SELECT
                COUNT(*) FILTER (WHERE status IN ('PENDING','RETRY')),
                COUNT(*) FILTER (WHERE status IN ('LEASED','RUNNING')),
                COUNT(*) FILTER (WHERE status IN ('FAILED','DEAD') AND created_at>NOW()-INTERVAL '24 hours')
                FROM trading_sync_jobs""")[0]
        finally:
            conn.close()
        now = datetime.now(timezone.utc)
        serialized = []
        for worker_id, instance_id, status, last_seen_at, current_job_id in workers:
            seen = as_utc(last_seen_at)
            online = (now - seen).total_seconds() <= 90
            serialized.append({
                "worker_id": worker_id,
                "instance_id": instance_id,
                "status": status if online else "OFFLINE",
                "online": online,
                "last_seen_at": _iso(seen),
                "busy": online and status == "BUSY",
                "current_job_id": current_job_id or None,
            })
        return {
            "status": "ok" if any(row["online"] for row in serialized) else "degraded",
            "online": sum(1 for row in serialized if row["online"]),
            "busy": sum(1 for row in serialized if row["busy"]),
            "queue_depth": int(queue[0] or 0),
            "claimed_jobs": int(queue[1] or 0),
            "failed_jobs_24h": int(queue[2] or 0),
            "workers": serialized,
        }

    def claim_job(self, worker_id: str, instance_id: str) -> dict | None:
        conn = self.get_conn()
        try:
            conn.run("BEGIN")
            rows = conn.run("""SELECT j.id,j.trading_account_id,j.job_type,j.attempts,
                a.user_id,a.login,a.server,c.encrypted_password,c.nonce,c.auth_tag,c.key_version,
                a.last_successful_sync_at,
                (SELECT MAX(d.executed_at) FROM trading_deals d
                 WHERE d.trading_account_id=a.id) AS latest_deal_at,
                j.range_from,j.range_to
                FROM trading_sync_jobs j JOIN trading_accounts a ON a.id=j.trading_account_id
                JOIN trading_credentials c ON c.trading_account_id=a.id
                LEFT JOIN trading_server_circuits circuit ON circuit.server=a.server
                WHERE j.status IN ('PENDING','RETRY') AND j.not_before<=NOW()
                AND j.attempts<j.max_attempts
                AND a.id NOT IN (SELECT CAST(value AS BIGINT)
                    FROM jsonb_array_elements_text(CAST(:copy_reserved_ids AS JSONB)))
                AND a.status NOT IN ('DISCONNECTED','AUTH_ERROR','ACCESS_EXPIRED')
                AND NOT EXISTS (SELECT 1 FROM trading_account_retry_state r
                    WHERE r.trading_account_id=a.id AND r.next_attempt_at>NOW())
                AND (j.job_type<>'TELEMETRY' OR EXISTS (
                    SELECT 1 FROM trading_workers compatible
                    WHERE compatible.worker_id=:worker_id
                    AND compatible.version ~ '^[0-9]+[.][0-9]+[.][0-9]+$'
                    AND (CAST(split_part(compatible.version,'.',1) AS INTEGER)>1 OR
                         (CAST(split_part(compatible.version,'.',1) AS INTEGER)=1 AND
                          CAST(split_part(compatible.version,'.',2) AS INTEGER)>=2))
                    AND compatible.last_seen_at>NOW()-INTERVAL '90 seconds'))
                AND (circuit.opened_until IS NULL OR circuit.opened_until<=NOW())
                ORDER BY j.priority DESC,j.created_at FOR UPDATE OF j SKIP LOCKED LIMIT 1""",
                worker_id=worker_id[:100], copy_reserved_ids=json.dumps(reserved_account_ids()))
            if not rows:
                conn.run("COMMIT")
                return None
            (job_id, account_id, job_type, attempts, user_id, login, server,
             ciphertext, nonce, tag, key_version, last_successful, latest_deal_at,
             requested_from, requested_to) = rows[0]
            subscription_rows = conn.run("""SELECT plan,subscription_status,current_period_end
                FROM trading_subscriptions WHERE user_id=:user_id""", user_id=user_id)
            subscription = (
                {"plan": subscription_rows[0][0], "subscription_status": subscription_rows[0][1],
                 "current_period_end": subscription_rows[0][2]}
                if subscription_rows else None
            )
            entitlements = resolve_entitlements(subscription, self.get_member(str(user_id)))
            access_state = reconcile_trading_access(conn, str(user_id), entitlements=entitlements)
            if (not entitlements.allowed or
                    int(account_id) in access_state.get("suspended_account_ids", [])):
                conn.run("COMMIT")
                return None
            password = self._cipher().decrypt(
                EncryptedCredential(bytes(ciphertext), bytes(nonce), bytes(tag)),
                self._credential_aad(int(account_id), str(user_id)),
            )
            now = datetime.now(timezone.utc)
            if requested_from:
                date_from = as_utc(requested_from)
            elif str(job_type) == "WEEKLY_RECONCILIATION":
                date_from = now - timedelta(days=self.weekly_reconciliation_days)
            elif str(job_type) == "DAILY_RECONCILIATION":
                date_from = now - timedelta(days=self.daily_reconciliation_days)
            elif latest_deal_at or last_successful:
                # The data high-water mark is safer than the last successful
                # connection time: an empty/delayed MT5 response must not move
                # the cursor past deals that the broker has not exposed yet.
                cursor = as_utc(latest_deal_at or last_successful)
                date_from = max(
                    cursor - timedelta(seconds=self.sync_overlap_seconds),
                    now - timedelta(seconds=self.incremental_max_lookback_seconds),
                )
            elif entitlements.historical_days:
                date_from = now - timedelta(days=entitlements.historical_days)
            else:
                date_from = datetime(2000, 1, 1, tzinfo=timezone.utc)
            scheduled_reconciliation = str(job_type) in {
                "DAILY_RECONCILIATION", "WEEKLY_RECONCILIATION"
            }
            if scheduled_reconciliation:
                date_to = now
            else:
                date_to = as_utc(requested_to) if requested_to else now
            run_id = str(uuid.uuid4())
            conn.run("""UPDATE trading_sync_jobs SET status='LEASED',attempts=attempts+1,
                worker_id=:worker_id,instance_id=:instance_id,locked_at=NOW(),heartbeat_at=NOW(),
                lease_expires_at=NOW()+(:lease_seconds*INTERVAL '1 second'),started_at=COALESCE(started_at,NOW()),
                range_from=:range_from,range_to=:range_to,imported_deals=0,received_deals=0
                WHERE id=:id""", id=job_id, worker_id=worker_id[:100], instance_id=instance_id[:100],
                lease_seconds=self.lease_seconds, range_from=date_from, range_to=date_to)
            conn.run("DELETE FROM trading_sync_batches WHERE sync_job_id=:id", id=job_id)
            conn.run("""INSERT INTO trading_sync_runs
                (id,sync_job_id,trading_account_id,worker_id,job_type,range_from,range_to)
                VALUES (:run_id,:job_id,:account_id,:worker_id,:job_type,:range_from,:range_to)""",
                run_id=run_id, job_id=job_id, account_id=account_id, worker_id=worker_id[:100],
                job_type=job_type, range_from=date_from, range_to=date_to)
            conn.run("UPDATE trading_accounts SET status='SYNCING',sync_status='CONNECTING',last_sync_at=NOW(),updated_at=NOW() WHERE id=:id", id=account_id)
            conn.run("""UPDATE trading_workers SET status='BUSY',current_job_id=:job_id,
                last_seen_at=NOW(),updated_at=NOW() WHERE worker_id=:worker_id""",
                job_id=job_id, worker_id=worker_id[:100])
            conn.run("""INSERT INTO trading_sync_events
                (trading_account_id,sync_job_id,event_name,worker_id)
                VALUES (:account_id,:job_id,'sync_started',:worker_id)""",
                account_id=account_id, job_id=job_id, worker_id=worker_id[:100])
            conn.run("COMMIT")
        except Exception:
            try: conn.run("ROLLBACK")
            except Exception: pass
            raise
        finally:
            conn.close()

        return {
            "id": str(job_id), "job_type": str(job_type), "account_id": int(account_id),
            "platform": "MT5", "login": str(login), "server": str(server), "password": password,
            "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
            "attempt": int(attempts or 0) + 1, "run_id": run_id,
            "credential_key_version": int(key_version or 1),
        }

    def heartbeat(self, job_id: str, worker_id: str) -> bool:
        conn = self.get_conn()
        try:
            rows = conn.run("""UPDATE trading_sync_jobs SET heartbeat_at=NOW(),status='RUNNING',
                lease_expires_at=NOW()+(:lease_seconds*INTERVAL '1 second')
                WHERE id=:id AND worker_id=:worker_id AND status IN ('LEASED','RUNNING') RETURNING id""",
                id=job_id, worker_id=worker_id, lease_seconds=self.lease_seconds)
            return bool(rows)
        finally:
            conn.close()

    def import_batch(self, job_id: str, worker_id: str, deals: list[dict], batch_id: str = "") -> dict:
        if not isinstance(deals, list) or len(deals) > 5000:
            raise ValueError("Lot de synchronisation invalide.")
        conn = self.get_conn()
        inserted_count = 0
        try:
            conn.run("BEGIN")
            jobs = conn.run("""SELECT trading_account_id FROM trading_sync_jobs
                WHERE id=:id AND worker_id=:worker_id AND status IN ('LEASED','RUNNING') FOR UPDATE""",
                id=job_id, worker_id=worker_id)
            if not jobs:
                conn.run("ROLLBACK")
                raise LookupError("Tâche de synchronisation introuvable.")
            account_id = int(jobs[0][0])
            if not batch_id:
                tickets = ",".join(str(int(item.get("ticket") or 0)) for item in deals)
                batch_id = hashlib.sha256(tickets.encode("ascii")).hexdigest()[:32]
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,100}", str(batch_id)):
                raise ValueError("Identifiant de lot invalide.")
            receipt = conn.run("""INSERT INTO trading_sync_batches
                (sync_job_id,batch_id,received_count) VALUES (:job_id,:batch_id,:received)
                ON CONFLICT DO NOTHING RETURNING batch_id""", job_id=job_id,
                batch_id=batch_id, received=len(deals))
            if not receipt:
                existing = conn.run("""SELECT received_count,inserted_count FROM trading_sync_batches
                    WHERE sync_job_id=:job_id AND batch_id=:batch_id""", job_id=job_id, batch_id=batch_id)[0]
                conn.run("COMMIT")
                return {"accepted": int(existing[0]), "inserted": int(existing[1]), "duplicate_batch": True}
            normalized_deals = [self._normalize_deal(deal) for deal in deals]
            if normalized_deals:
                payload = json.dumps(normalized_deals, separators=(",", ":"), default=str)
                inserted_count = int(conn.run("""WITH incoming AS (
                    SELECT * FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS x(
                        ticket BIGINT,order_ticket BIGINT,position_id BIGINT,symbol TEXT,
                        deal_type TEXT,entry_type TEXT,reason TEXT,is_trading BOOLEAN,
                        volume NUMERIC,price NUMERIC,profit NUMERIC,commission NUMERIC,
                        swap NUMERIC,fee NUMERIC,magic BIGINT,comment TEXT,executed_at TIMESTAMPTZ
                    )
                ), upserted AS (
                    INSERT INTO trading_deals
                        (trading_account_id,mt5_deal_ticket,mt5_order_ticket,mt5_position_id,
                         symbol,deal_type,entry_type,reason,is_trading_deal,volume,price,profit,
                         commission,swap,fee,magic_number,comment,executed_at)
                    SELECT :account_id,ticket,order_ticket,position_id,symbol,deal_type,
                         entry_type,reason,is_trading,volume,price,profit,commission,swap,
                         fee,magic,comment,executed_at FROM incoming
                    ON CONFLICT (trading_account_id,mt5_deal_ticket) DO UPDATE SET
                         mt5_order_ticket=EXCLUDED.mt5_order_ticket,
                         mt5_position_id=EXCLUDED.mt5_position_id,symbol=EXCLUDED.symbol,
                         deal_type=EXCLUDED.deal_type,entry_type=EXCLUDED.entry_type,
                         reason=EXCLUDED.reason,is_trading_deal=EXCLUDED.is_trading_deal,
                         volume=EXCLUDED.volume,price=EXCLUDED.price,profit=EXCLUDED.profit,
                         commission=EXCLUDED.commission,swap=EXCLUDED.swap,fee=EXCLUDED.fee,
                         magic_number=EXCLUDED.magic_number,comment=EXCLUDED.comment,
                         executed_at=EXCLUDED.executed_at,updated_at=NOW()
                    RETURNING (xmax = 0) AS was_inserted
                ) SELECT COUNT(*) FILTER (WHERE was_inserted) FROM upserted""",
                    payload=payload, account_id=account_id)[0][0] or 0)
            conn.run("""UPDATE trading_sync_jobs SET imported_deals=imported_deals+:count,
                received_deals=received_deals+:received,heartbeat_at=NOW(),status='RUNNING',
                lease_expires_at=NOW()+(:lease_seconds*INTERVAL '1 second') WHERE id=:id""",
                count=inserted_count, received=len(deals), lease_seconds=self.lease_seconds, id=job_id)
            conn.run("""UPDATE trading_sync_runs SET deals_received=deals_received+:received,
                deals_inserted=deals_inserted+:inserted WHERE sync_job_id=:id AND status='RUNNING'""",
                received=len(deals), inserted=inserted_count, id=job_id)
            conn.run("""UPDATE trading_sync_batches SET inserted_count=:inserted
                WHERE sync_job_id=:job_id AND batch_id=:batch_id""",
                inserted=inserted_count, job_id=job_id, batch_id=batch_id)
            conn.run("""UPDATE trading_accounts SET sync_status='IMPORTING',updated_at=NOW()
                WHERE id=:account_id""", account_id=account_id)
            conn.run("COMMIT")
            return {"accepted": len(deals), "inserted": inserted_count}
        except Exception:
            try: conn.run("ROLLBACK")
            except Exception: pass
            raise
        finally:
            conn.close()

    @staticmethod
    def _normalize_deal(deal: dict) -> dict:
        if not isinstance(deal, dict):
            raise ValueError("Deal invalide")
        ticket = int(deal.get("ticket") or 0)
        if ticket <= 0:
            raise ValueError("Ticket MT5 invalide")
        deal_type = str(deal.get("deal_type") or "")[:30].upper()
        entry_type = str(deal.get("entry_type") or "")[:20].upper()
        executed_at = as_utc(str(deal.get("executed_at") or ""))
        if executed_at > datetime.now(timezone.utc) + timedelta(days=1):
            raise ValueError("Horodatage deal invalide")
        return {
            "ticket": ticket,
            "order_ticket": int(deal.get("order_ticket") or 0) or None,
            "position_id": int(deal.get("position_id") or 0) or None,
            "symbol": str(deal.get("symbol") or "")[:40].upper(),
            "deal_type": deal_type,
            "entry_type": entry_type,
            "reason": str(deal.get("reason") or "")[:40].upper(),
            "is_trading": bool(deal.get("is_trading_deal")) and deal_type in {"BUY", "SELL"},
            "volume": _safe_decimal(deal.get("volume"), minimum=Decimal("0"), maximum=Decimal("1000000")),
            "price": _safe_decimal(deal.get("price"), minimum=Decimal("0"), maximum=Decimal("1e15")),
            "profit": _safe_decimal(deal.get("profit"), minimum=Decimal("-1e15"), maximum=Decimal("1e15")),
            "commission": _safe_decimal(deal.get("commission"), minimum=Decimal("-1e15"), maximum=Decimal("1e15")),
            "swap": _safe_decimal(deal.get("swap"), minimum=Decimal("-1e15"), maximum=Decimal("1e15")),
            "fee": _safe_decimal(deal.get("fee"), minimum=Decimal("-1e15"), maximum=Decimal("1e15")),
            "magic": int(deal.get("magic_number") or 0) or None,
            "comment": str(deal.get("comment") or "")[:500],
            "executed_at": executed_at,
        }

    @staticmethod
    def _normalize_mt5_entity(entity_type: str, item: dict) -> tuple[int, dict]:
        if entity_type not in {"POSITION", "ORDER"} or not isinstance(item, dict):
            raise ValueError("État MT5 invalide.")
        id_key = "position_id" if entity_type == "POSITION" else "order_id"
        entity_id = int(item.get(id_key) or item.get("ticket") or 0)
        if entity_id <= 0:
            raise ValueError("Identifiant MT5 invalide.")
        numeric_fields = {
            "volume", "volume_initial", "volume_current", "price_open", "price_current",
            "price_stoplimit", "sl", "tp", "profit", "swap",
        }
        integer_fields = {"ticket", "position_id", "order_id", "magic"}
        text_limits = {"symbol": 40, "type": 40, "reason": 40, "comment": 500,
                       "opened_at": 50, "updated_at": 50, "created_at": 50, "expires_at": 50}
        normalized: dict = {}
        for key, value in item.items():
            if key in numeric_fields:
                normalized[key] = str(_safe_decimal(
                    value, minimum=Decimal("-1e15"), maximum=Decimal("1e15")
                ))
            elif key in integer_fields:
                normalized[key] = int(value or 0)
            elif key in text_limits:
                normalized[key] = str(value or "")[:text_limits[key]]
        normalized[id_key] = entity_id
        return entity_id, normalized

    @staticmethod
    def _behavior_fields(entity_type: str) -> set[str]:
        if entity_type == "POSITION":
            return {"type", "volume", "sl", "tp"}
        return {"type", "volume_initial", "volume_current", "price_open",
                "price_stoplimit", "sl", "tp"}

    def _record_mt5_snapshot(self, conn, account_id: int, job_id: str,
                             entity_type: str, items: list[dict]) -> int:
        if not isinstance(items, list) or len(items) > 2000:
            raise ValueError("Instantané MT5 invalide.")
        existing_rows = conn.run("""SELECT entity_id,payload,is_active FROM trading_mt5_state
            WHERE trading_account_id=:account_id AND entity_type=:entity_type FOR UPDATE""",
            account_id=account_id, entity_type=entity_type)
        existing = {int(row[0]): {"payload": dict(row[1] or {}), "active": bool(row[2])}
                    for row in existing_rows}
        incoming: dict[int, dict] = {}
        for item in items:
            entity_id, payload = self._normalize_mt5_entity(entity_type, item)
            incoming[entity_id] = payload
        recorded = 0
        for entity_id, payload in incoming.items():
            previous = existing.get(entity_id)
            event_type = None
            changed: list[str] = []
            if previous is None or not previous["active"]:
                event_type = f"{entity_type}_OPENED"
            else:
                tracked = self._behavior_fields(entity_type)
                changed = sorted(key for key in tracked
                                 if previous["payload"].get(key) != payload.get(key))
                if changed:
                    event_type = f"{entity_type}_CHANGED"
            conn.run("""INSERT INTO trading_mt5_state
                (trading_account_id,entity_type,entity_id,payload,is_active)
                VALUES (:account_id,:entity_type,:entity_id,CAST(:payload AS jsonb),TRUE)
                ON CONFLICT (trading_account_id,entity_type,entity_id) DO UPDATE SET
                payload=EXCLUDED.payload,is_active=TRUE,last_observed_at=NOW(),closed_at=NULL""",
                account_id=account_id, entity_type=entity_type, entity_id=entity_id,
                payload=json.dumps(payload, separators=(",", ":")))
            if event_type:
                conn.run("""INSERT INTO trading_mt5_events
                    (trading_account_id,sync_job_id,entity_type,entity_id,event_type,
                     changed_fields,previous_state,current_state)
                    VALUES (:account_id,:job_id,:entity_type,:entity_id,:event_type,
                     CAST(:changed AS jsonb),CAST(:previous AS jsonb),CAST(:current AS jsonb))
                    ON CONFLICT DO NOTHING""", account_id=account_id, job_id=job_id,
                    entity_type=entity_type, entity_id=entity_id, event_type=event_type,
                    changed=json.dumps(changed),
                    previous=json.dumps(previous["payload"], separators=(",", ":")) if previous else None,
                    current=json.dumps(payload, separators=(",", ":")))
                recorded += 1
        for entity_id, previous in existing.items():
            if previous["active"] and entity_id not in incoming:
                event_type = f"{entity_type}_CLOSED"
                conn.run("""UPDATE trading_mt5_state SET is_active=FALSE,last_observed_at=NOW(),
                    closed_at=NOW() WHERE trading_account_id=:account_id
                    AND entity_type=:entity_type AND entity_id=:entity_id""",
                    account_id=account_id, entity_type=entity_type, entity_id=entity_id)
                conn.run("""INSERT INTO trading_mt5_events
                    (trading_account_id,sync_job_id,entity_type,entity_id,event_type,
                     previous_state,current_state)
                    VALUES (:account_id,:job_id,:entity_type,:entity_id,:event_type,
                     CAST(:previous AS jsonb),NULL) ON CONFLICT DO NOTHING""",
                    account_id=account_id, job_id=job_id, entity_type=entity_type,
                    entity_id=entity_id, event_type=event_type,
                    previous=json.dumps(previous["payload"], separators=(",", ":")))
                recorded += 1
        return recorded

    def complete_job(self, job_id: str, worker_id: str, account: dict, duration_ms: int,
                     received_deals: int | None = None, source_pnl=None,
                     positions: list[dict] | None = None, orders: list[dict] | None = None,
                     terminal: dict | None = None) -> dict:
        required = {"broker", "server", "currency", "balance", "equity", "margin", "free_margin", "leverage", "access_mode"}
        if not isinstance(account, dict) or not required.issubset(account):
            raise ValueError("Informations de compte incomplètes.")
        if account.get("access_mode") != "READ_ONLY" and os.environ.get("MT5_REQUIRE_READ_ONLY", "false").lower() not in {"0", "false", "no"}:
            raise PermissionError("Le compte n’est pas connecté en lecture seule.")
        conn = self.get_conn()
        try:
            conn.run("BEGIN")
            rows = conn.run("""SELECT j.trading_account_id,j.imported_deals,j.received_deals,
                j.job_type,j.range_from,j.range_to,a.login,a.server
                FROM trading_sync_jobs j JOIN trading_accounts a ON a.id=j.trading_account_id
                WHERE j.id=:id AND j.worker_id=:worker_id AND j.status IN ('LEASED','RUNNING') FOR UPDATE""",
                id=job_id, worker_id=worker_id)
            if not rows:
                conn.run("ROLLBACK")
                return {
                    "ignored": True,
                    "reason": "lease_lost",
                    "status": "UNCHANGED",
                    "imported_deals": 0,
                    "received_deals": 0,
                    "telemetry_events": 0,
                }
            (raw_account_id, imported, stored_received, job_type, range_from, range_to,
             expected_login, expected_server) = rows[0]
            account_id = int(raw_account_id)
            imported = int(imported or 0)
            received = int(stored_received or 0)
            if received_deals is not None and int(received_deals) != received:
                raise ValueError("Le nombre de deals reçu ne correspond pas aux lots importés.")
            if str(account.get("login") or "") != str(expected_login):
                raise ValueError("Le compte MT5 connecté ne correspond pas au compte demandé.")
            if server_identity(account.get("server")) != server_identity(expected_server):
                raise ValueError("Le serveur MT5 connecté ne correspond pas au serveur demandé.")
            values = {
                "broker": str(account["broker"] or "")[:120],
                "server": str(account["server"] or "")[:120],
                "currency": str(account["currency"] or "")[:12].upper(),
                "account_type": str(account.get("account_type") or "")[:40],
                "balance": _safe_decimal(account["balance"]),
                "equity": _safe_decimal(account["equity"]),
                "margin": _safe_decimal(account["margin"]),
                "free_margin": _safe_decimal(account["free_margin"]),
                "leverage": max(0, int(account["leverage"] or 0)),
                "access_mode": str(account["access_mode"]),
            }
            is_telemetry = str(job_type) == "TELEMETRY"
            telemetry_received = positions is not None and orders is not None
            telemetry_timestamp = ",last_telemetry_at=NOW()" if telemetry_received else ""
            conn.run(f"""UPDATE trading_accounts SET broker=:broker,server=:server,currency=:currency,account_type=:account_type,
                balance=:balance,equity=:equity,margin=:margin,free_margin=:free_margin,
                leverage=:leverage,access_mode=:access_mode,status='SYNCED',sync_status='SYNCED',
                last_error_code='',last_error_message='',updated_at=NOW(){telemetry_timestamp}
                WHERE id=:account_id""", account_id=account_id, **values)
            recent_snapshot = conn.run("""SELECT 1 FROM trading_account_snapshots
                WHERE trading_account_id=:account_id AND captured_at>NOW()-INTERVAL '5 minutes' LIMIT 1""",
                account_id=account_id)
            if not recent_snapshot or not is_telemetry:
                conn.run("""INSERT INTO trading_account_snapshots
                    (trading_account_id,balance,equity,margin,free_margin)
                    VALUES (:account_id,:balance,:equity,:margin,:free_margin)""",
                    account_id=account_id, **values)
            telemetry_events = 0
            if positions is not None:
                telemetry_events += self._record_mt5_snapshot(
                    conn, account_id, job_id, "POSITION", positions
                )
            if orders is not None:
                telemetry_events += self._record_mt5_snapshot(
                    conn, account_id, job_id, "ORDER", orders
                )
            terminal = terminal or {}
            if terminal and not bool(terminal.get("connected", False)):
                raise ValueError("Le terminal MT5 n’est plus connecté.")
            db_count = received
            pnl_delta = Decimal("0")
            recon_status = "PASS"
            if not is_telemetry:
                db_rollup = conn.run("""SELECT COUNT(*),COALESCE(SUM(profit+commission+swap+fee),0)
                    FROM trading_deals WHERE trading_account_id=:account_id
                    AND executed_at>=:range_from AND executed_at<=:range_to""",
                    account_id=account_id, range_from=range_from, range_to=range_to)[0]
                db_count, db_pnl = int(db_rollup[0] or 0), Decimal(str(db_rollup[1] or 0))
                pnl_delta = Decimal("0") if source_pnl is None else db_pnl - _safe_decimal(source_pnl)
                count_matches = db_count == received
                recon_status = (
                    "PASS" if count_matches and
                    (source_pnl is None or abs(pnl_delta) <= Decimal("0.01"))
                    else "MISMATCH"
                )
            if not is_telemetry and (str(job_type) in {"DAILY_RECONCILIATION","WEEKLY_RECONCILIATION","MANUAL","ADMIN_RECONCILIATION","INTEGRITY_REPAIR"} or recon_status != "PASS") and (str(job_type) != "INTEGRITY_REPAIR" or recon_status == "PASS"):
                conn.run("""INSERT INTO trading_reconciliation_reports
                    (trading_account_id,sync_job_id,range_from,range_to,mt5_count,db_count,
                     missing_count,repaired_count,pnl_delta,status)
                    VALUES (:account_id,:job_id,:range_from,:range_to,:mt5_count,:db_count,
                     :missing,:repaired,:pnl_delta,:status)""", account_id=account_id, job_id=job_id,
                    range_from=range_from, range_to=range_to, mt5_count=received, db_count=db_count,
                    missing=abs(db_count - received), repaired=imported,
                    pnl_delta=pnl_delta, status=recon_status)
            if str(job_type) == "INTEGRITY_REPAIR" and recon_status != "PASS":
                conn.run("""UPDATE trading_reconciliation_reports SET mt5_count=:mt5_count,
                    db_count=:db_count,missing_count=:missing,pnl_delta=:pnl_delta
                    WHERE trading_account_id=:account_id AND range_from=:range_from
                    AND range_to=:range_to AND status='MISMATCH' AND resolved_at IS NULL""",
                    mt5_count=received,db_count=db_count,missing=abs(db_count-received),
                    pnl_delta=pnl_delta,account_id=account_id,range_from=range_from,range_to=range_to)
            if not is_telemetry and recon_status == "PASS":
                conn.run("UPDATE trading_accounts SET last_successful_sync_at=NOW() WHERE id=:id",id=account_id)
            resolve_covered_reports(conn)
            unresolved_integrity = bool(conn.run("""SELECT 1 FROM trading_reconciliation_reports
                WHERE trading_account_id=:id AND status='MISMATCH' AND resolved_at IS NULL LIMIT 1""",id=account_id))
            if unresolved_integrity:
                conn.run("""UPDATE trading_accounts SET status='SYNC_ERROR',sync_status='SYNC_ERROR',
                    last_error_code='RECONCILIATION_MISMATCH',
                    last_error_message='Écart détecté dans l’historique. Vérification automatique en cours.'
                    WHERE id=:id""",id=account_id)
            reconcile_columns = ""
            if str(job_type) == "DAILY_RECONCILIATION":
                reconcile_columns = ",last_reconciliation_at=NOW()"
            elif str(job_type) == "WEEKLY_RECONCILIATION":
                reconcile_columns = ",last_reconciliation_at=NOW(),last_deep_reconciliation_at=NOW()"
            if reconcile_columns and recon_status == "PASS":
                conn.run(f"UPDATE trading_accounts SET updated_at=NOW(){reconcile_columns} WHERE id=:id", id=account_id)
            conn.run("""UPDATE trading_sync_jobs SET status=:status,completed_at=NOW(),finished_at=NOW(),
                last_error_code=:error,heartbeat_at=NOW(),lease_expires_at=NULL WHERE id=:id""",
                id=job_id,status='SUCCESS' if recon_status=='PASS' else 'DEAD',
                error='' if recon_status=='PASS' else 'RECONCILIATION_MISMATCH')
            conn.run("""UPDATE trading_sync_runs SET status=:status,error_code=:error,finished_at=NOW()
                WHERE sync_job_id=:id AND status='RUNNING'""",id=job_id,
                status='SUCCESS' if recon_status=='PASS' else 'FAILED',
                error='' if recon_status=='PASS' else 'RECONCILIATION_MISMATCH')
            conn.run("""UPDATE trading_workers SET status='ONLINE',current_job_id='',
                last_seen_at=NOW(),updated_at=NOW() WHERE worker_id=:worker_id""",
                worker_id=worker_id[:100])
            conn.run("""INSERT INTO trading_sync_events
                (trading_account_id,sync_job_id,event_name,worker_id,duration_ms,deals_count,error_code)
                VALUES (:account_id,:job_id,:event,:worker_id,:duration,:count,:error)""",
                account_id=account_id, job_id=job_id, worker_id=worker_id[:100],
                duration=max(0, int(duration_ms or 0)), count=imported,
                event='sync_success' if recon_status=='PASS' else 'integrity_failed',
                error='' if recon_status=='PASS' else 'RECONCILIATION_MISMATCH')
            if recon_status == "PASS" and not unresolved_integrity:
                clear_failures(conn, account_id)
            elif recon_status != "PASS":
                record_failure(conn, account_id, "RECONCILIATION_MISMATCH")
            conn.run("""INSERT INTO trading_server_circuits (server,failure_count,opened_until,last_error_code)
                VALUES (:server,0,NULL,'') ON CONFLICT (server) DO UPDATE SET
                failure_count=0,opened_until=NULL,last_error_code='',window_started_at=NOW(),updated_at=NOW()""",
                server=str(expected_server))
            conn.run("COMMIT")
            return {"account_id": account_id, "imported_deals": imported,
                    "received_deals": received, "telemetry_events": telemetry_events,
                    "status": "SYNC_ERROR" if unresolved_integrity else "SYNCED", "integrity": recon_status}
        except Exception:
            try: conn.run("ROLLBACK")
            except Exception: pass
            raise
        finally:
            conn.close()

    def fail_job(self, job_id: str, worker_id: str, code: str, retryable: bool, *,
                 native_error_code=None, phase="", duration_ms=None) -> dict:
        safe_messages = {
            "AUTH_ERROR": "Les identifiants fournis sont incorrects.",
            "TRADING_PASSWORD_REJECTED": "Utilisez uniquement le mot de passe investisseur (lecture seule).",
            "SERVER_NOT_FOUND": "Le serveur MetaTrader indiqué n’a pas pu être trouvé.",
            "BROKER_UNAVAILABLE": "La connexion au broker est momentanément indisponible.",
            "TERMINAL_ERROR": "Le service MetaTrader est momentanément indisponible.",
            "NETWORK_ERROR": "La connexion réseau du worker est momentanément indisponible.",
            "DB_ERROR": "La base de données est momentanément indisponible.",
            "SYNC_ERROR": "La synchronisation n’a pas pu se terminer.",
            "WORKER_TIMEOUT": "Le moteur de synchronisation a été relancé automatiquement.",
        }
        normalized = code if code in safe_messages else "SYNC_ERROR"
        message = safe_messages[normalized]
        conn = self.get_conn()
        try:
            conn.run("BEGIN")
            rows = conn.run("""SELECT j.trading_account_id,j.attempts,j.max_attempts,a.server,
                    a.last_successful_sync_at,
                    (SELECT COUNT(*) FROM trading_sync_events e
                     WHERE e.trading_account_id=a.id AND e.event_name='sync_failed'
                     AND e.error_code='AUTH_ERROR'
                     AND (a.last_successful_sync_at IS NULL OR e.created_at>a.last_successful_sync_at))
                FROM trading_sync_jobs j JOIN trading_accounts a ON a.id=j.trading_account_id
                WHERE j.id=:id AND j.worker_id=:worker_id AND j.status IN ('LEASED','RUNNING') FOR UPDATE""",
                id=job_id, worker_id=worker_id)
            if not rows:
                conn.run("ROLLBACK")
                # The lease may have expired just before a slow native MT5 call
                # returned.  Treat the late report as an idempotent no-op: the
                # replacement owner remains authoritative and the old worker
                # can immediately resume polling instead of entering an error
                # loop.
                return {
                    "retrying": False,
                    "retry_in_seconds": None,
                    "ignored": True,
                    "reason": "lease_lost",
                }
            (raw_account_id, raw_attempts, raw_max_attempts, server,
             last_successful, previous_auth_failures) = rows[0]
            account_id = int(raw_account_id)
            attempts, max_attempts = int(raw_attempts), int(raw_max_attempts)
            recent_success = bool(
                last_successful and
                datetime.now(timezone.utc) - as_utc(last_successful) <=
                timedelta(hours=self.auth_recovery_window_hours)
            )
            transient_auth = bool(
                normalized == "AUTH_ERROR" and recent_success and
                int(previous_auth_failures or 0) + 1 < self.auth_failure_threshold
            )
            should_retry = bool(
                attempts < max_attempts and
                ((bool(retryable) and normalized != "AUTH_ERROR") or transient_auth)
            )
            if transient_auth:
                message = "Connexion MT5 temporairement interrompue; nouvelle tentative automatique."
            next_status = "RETRY" if should_retry else "DEAD"
            delay = max(RETRY_DELAYS_SECONDS[min(max(0, attempts - 1), len(RETRY_DELAYS_SECONDS) - 1)],
                        record_failure(conn, account_id, normalized))
            conn.run("""UPDATE trading_sync_jobs SET status=:status,not_before=NOW()+(:delay*INTERVAL '1 second'),
                last_error_code=:code,last_error_message=:message,heartbeat_at=NOW(),
                worker_id=CASE WHEN :status='RETRY' THEN '' ELSE worker_id END,
                instance_id=CASE WHEN :status='RETRY' THEN '' ELSE instance_id END,
                lease_expires_at=NULL,finished_at=CASE WHEN :status='DEAD' THEN NOW() ELSE NULL END,
                completed_at=CASE WHEN :status='DEAD' THEN NOW() ELSE NULL END
                WHERE id=:id""", status=next_status, delay=delay, code=normalized,
                message=message, id=job_id)
            conn.run("""UPDATE trading_sync_runs SET status=:status,error_code=:code,finished_at=NOW()
                WHERE sync_job_id=:id AND status='RUNNING'""",
                status="RETRY" if should_retry else "FAILED", code=normalized, id=job_id)
            account_status = {
                "TRADING_PASSWORD_REJECTED": "AUTH_ERROR",
                "SERVER_NOT_FOUND": "BROKER_UNAVAILABLE",
            }.get(normalized, normalized if normalized in ACCOUNT_STATUSES else "SYNC_ERROR")
            if transient_auth:
                account_status = "SYNC_ERROR"
            conn.run("""UPDATE trading_accounts SET status=:status,sync_status=:sync_status,
                last_error_code=:code,last_error_message=:message,updated_at=NOW()
                WHERE id=:account_id""", status=account_status,
                sync_status="RETRYING" if should_retry else account_status,
                code=normalized, message=message, account_id=account_id)
            conn.run("""INSERT INTO trading_sync_events
                (trading_account_id,sync_job_id,event_name,worker_id,error_code,native_error_code,phase,duration_ms)
                VALUES (:account_id,:job_id,'sync_failed',:worker_id,:code,:native,:phase,:duration)""",
                account_id=account_id, job_id=job_id, worker_id=worker_id[:100], code=normalized,
                native=normalize_diagnostic(native_error_code),
                phase=phase if isinstance(phase,str) and phase in {'connect','identity','history','snapshot','upload','complete'} else '',
                duration=max(0,min(int(duration_ms),86400000)) if isinstance(duration_ms,int) else None)
            conn.run("""UPDATE trading_workers SET status='ONLINE',current_job_id='',
                last_seen_at=NOW(),updated_at=NOW() WHERE worker_id=:worker_id""",
                worker_id=worker_id[:100])
            if normalized in {"BROKER_UNAVAILABLE", "NETWORK_ERROR"}:
                threshold = max(3, int(os.environ.get("MT5_CIRCUIT_FAILURE_THRESHOLD", "3")))
                conn.run("""INSERT INTO trading_server_circuits
                    (server,failure_count,window_started_at,opened_until,last_error_code)
                    VALUES (:server,1,NOW(),NULL,:code)
                    ON CONFLICT (server) DO UPDATE SET
                    failure_count=trading_server_circuits.failure_count+1,
                    window_started_at=CASE WHEN trading_server_circuits.failure_count=0
                        THEN NOW() ELSE trading_server_circuits.window_started_at END,
                    opened_until=CASE WHEN
                        trading_server_circuits.failure_count+1>=:threshold
                        THEN NOW()+INTERVAL '15 minutes' ELSE trading_server_circuits.opened_until END,
                    last_error_code=:code,updated_at=NOW()""",
                    server=str(server), code=normalized, threshold=threshold)
            conn.run("COMMIT")
            return {"retrying": should_retry, "retry_in_seconds": delay if should_retry else None}
        except Exception:
            try: conn.run("ROLLBACK")
            except Exception: pass
            raise
        finally:
            conn.close()

    def verify_account_integrity(self, user_id: str, account_id: int) -> dict:
        """Run cheap, deterministic integrity checks without exposing credentials."""
        conn = self.get_conn()
        try:
            accounts = conn.run("""SELECT currency,server,last_successful_sync_at,status
                FROM trading_accounts WHERE id=:id AND user_id=:user_id""",
                id=account_id, user_id=user_id)
            if not accounts:
                raise LookupError("Compte de trading introuvable.")
            currency, server, last_successful, account_status = accounts[0]
            duplicate_count = int(conn.run("""SELECT COUNT(*) FROM (
                SELECT mt5_deal_ticket FROM trading_deals WHERE trading_account_id=:id
                GROUP BY mt5_deal_ticket HAVING COUNT(*)>1) duplicates""", id=account_id)[0][0] or 0)
            invalid_count = int(conn.run("""SELECT COUNT(*) FROM trading_deals
                WHERE trading_account_id=:id AND (
                    executed_at>NOW()+INTERVAL '1 day' OR executed_at<TIMESTAMPTZ '1990-01-01'
                    OR volume<0 OR ABS(profit)>1e15 OR ABS(commission)>1e15
                    OR ABS(swap)>1e15 OR ABS(fee)>1e15)""", id=account_id)[0][0] or 0)
            recon = conn.run("""SELECT status,missing_count,pnl_delta,created_at
                FROM trading_reconciliation_reports WHERE trading_account_id=:id
                AND (status<>'MISMATCH' OR resolved_at IS NULL)
                ORDER BY (status='MISMATCH' AND resolved_at IS NULL) DESC,created_at DESC LIMIT 1""", id=account_id)
        finally:
            conn.close()
        age_seconds = None
        if last_successful:
            age_seconds = max(0, int((datetime.now(timezone.utc) - as_utc(last_successful)).total_seconds()))
        stale_threshold = max(self.sync_interval_seconds * 3, 900)
        issues = []
        if duplicate_count:
            issues.append("DUPLICATE_DEALS")
        if invalid_count:
            issues.append("INVALID_DEALS")
        if not last_successful:
            issues.append("NEVER_SYNCED")
        elif age_seconds is not None and age_seconds > stale_threshold:
            issues.append("STALE")
        if recon and (recon[0][0] != "PASS" or int(recon[0][1] or 0) > 0 or abs(Decimal(str(recon[0][2] or 0))) > Decimal("0.01")):
            issues.append("RECONCILIATION_MISMATCH")
        health = "BROKEN" if any(issue in issues for issue in ("DUPLICATE_DEALS", "INVALID_DEALS", "RECONCILIATION_MISMATCH")) else (
            "WARNING" if issues else "HEALTHY"
        )
        return {
            "account_id": account_id,
            "health": health,
            "display_status": "SYNC_DELAYED" if "STALE" in issues else str(account_status),
            "last_verified_at": _iso(last_successful),
            "stale_seconds": age_seconds,
            "issues": issues,
            "checks": {"duplicates": duplicate_count, "invalid_deals": invalid_count,
                       "currency": currency or None, "server": server},
            "last_reconciliation": ({"status": recon[0][0], "missing": int(recon[0][1] or 0),
                                      "pnl_delta": float(recon[0][2] or 0), "at": _iso(recon[0][3])}
                                     if recon else None),
        }

    def queue_health(self) -> dict:
        conn = self.get_conn()
        try:
            row = conn.run("""SELECT
                COUNT(*) FILTER (WHERE j.status IN ('PENDING','RETRY')
                    AND j.not_before<=NOW()
                    AND (circuit.opened_until IS NULL OR circuit.opened_until<=NOW())
                    AND (budget.next_attempt_at IS NULL OR budget.next_attempt_at<=NOW())),
                COUNT(*) FILTER (WHERE j.status IN ('LEASED','RUNNING')),
                COUNT(*) FILTER (WHERE j.status='DEAD'
                    AND j.created_at>NOW()-INTERVAL '24 hours'),
                MIN(j.created_at) FILTER (WHERE j.status IN ('PENDING','RETRY')
                    AND j.not_before<=NOW()
                    AND (circuit.opened_until IS NULL OR circuit.opened_until<=NOW())
                    AND (budget.next_attempt_at IS NULL OR budget.next_attempt_at<=NOW())),
                COUNT(*) FILTER (WHERE j.status='SUCCESS'
                    AND j.completed_at>NOW()-INTERVAL '24 hours'),
                AVG(EXTRACT(EPOCH FROM (j.finished_at-j.started_at))*1000)
                    FILTER (WHERE j.status='SUCCESS'
                    AND j.finished_at>NOW()-INTERVAL '24 hours')
                FROM trading_sync_jobs j
                LEFT JOIN trading_accounts a ON a.id=j.trading_account_id
                LEFT JOIN trading_server_circuits circuit ON circuit.server=a.server
                LEFT JOIN trading_account_retry_state budget ON budget.trading_account_id=a.id""")[0]
            stale = int(conn.run("""SELECT COUNT(*) FROM trading_accounts a
                JOIN trading_credentials c ON c.trading_account_id=a.id
                WHERE a.status NOT IN ('DISCONNECTED','ACCESS_EXPIRED','AUTH_ERROR') AND
                (a.last_successful_sync_at IS NULL OR
                 a.last_successful_sync_at<NOW()-(:seconds*INTERVAL '1 second'))""",
                seconds=max(self.sync_interval_seconds * 3, 900))[0][0] or 0)
            integrity = int(conn.run("""SELECT COUNT(DISTINCT trading_account_id)
                FROM trading_reconciliation_reports WHERE status='MISMATCH' AND resolved_at IS NULL""")[0][0])
        finally:
            conn.close()
        oldest_age = None
        if row[3]:
            oldest_age = int((datetime.now(timezone.utc) - as_utc(row[3])).total_seconds())
        queue_blocked = bool(oldest_age is not None and oldest_age > max(900, self.sync_interval_seconds * 3))
        unsuccessful = bool(int(row[2] or 0) and not int(row[4] or 0))
        return {"status": "degraded" if queue_blocked or stale or unsuccessful or integrity else "ok",
                "queue_depth": int(row[0] or 0), "running": int(row[1] or 0),
                "dead_24h": int(row[2] or 0), "oldest_pending_seconds": oldest_age,
                "success_24h": int(row[4] or 0), "average_duration_ms": round(float(row[5] or 0), 1),
                "stale_accounts": stale, "integrity_incidents": integrity}

    def force_reconciliation(self, account_id: int, *, days: int | None = None) -> dict:
        conn = self.get_conn()
        try:
            rows = conn.run("SELECT id FROM trading_accounts WHERE id=:id", id=account_id)
            if not rows:
                raise LookupError("Compte de trading introuvable.")
            requested_days = max(1, min(int(days or self.weekly_reconciliation_days), 3650))
            job_id = self._enqueue(
                conn, account_id, "ADMIN_RECONCILIATION", priority=120,
                range_from=datetime.now(timezone.utc) - timedelta(days=requested_days),
                range_to=datetime.now(timezone.utc),
            )
            self._audit(conn, "admin", account_id, "ADMIN_FORCE_RECONCILIATION", {"days": requested_days})
            return {"queued": bool(job_id), "job_id": job_id}
        finally:
            conn.close()

    def retry_dead_job(self, job_id: str) -> dict:
        conn = self.get_conn()
        try:
            rows = conn.run("""UPDATE trading_sync_jobs SET status='RETRY',not_before=NOW(),
                worker_id='',instance_id='',locked_at=NULL,heartbeat_at=NULL,lease_expires_at=NULL,
                completed_at=NULL,finished_at=NULL,last_error_code='',last_error_message=''
                WHERE id=:id AND status IN ('DEAD','FAILED') RETURNING trading_account_id""", id=job_id)
            if not rows:
                raise LookupError("Tâche introuvable ou déjà active.")
            self._audit(conn, "admin", int(rows[0][0]), "ADMIN_RETRY_JOB", {"job_id": job_id})
            return {"queued": True, "job_id": job_id}
        finally:
            conn.close()

    def _scope_account_ids(self, conn, user_id: str, scope: str) -> tuple[list[int], str]:
        entitlements = self.entitlements(user_id)
        rows = conn.run("""SELECT id,currency FROM trading_accounts
            WHERE user_id=:user_id AND status NOT IN ('DISCONNECTED','ACCESS_EXPIRED')
            ORDER BY created_at,id""", user_id=user_id)
        rows = rows[:max(0, int(entitlements["max_accounts"]))]
        if scope != "all":
            try:
                account_id = int(scope)
            except (TypeError, ValueError) as exc:
                raise ValueError("Compte invalide.") from exc
            rows = [row for row in rows if int(row[0]) == account_id]
        if not rows:
            raise LookupError("Compte de trading introuvable.")
        currencies = {str(row[1] or "") for row in rows}
        if len(currencies) > 1:
            raise ValueError("Les comptes dans des devises différentes ne peuvent pas être agrégés.")
        return [int(row[0]) for row in rows], next(iter(currencies), "")

    @staticmethod
    def _account_where(account_ids: list[int]) -> tuple[str, dict]:
        params = {f"account_{index}": account_id for index, account_id in enumerate(account_ids)}
        return ",".join(f":account_{index}" for index in range(len(account_ids))), params

    def _fetch_deals(self, conn, account_ids: list[int], start=None, end=None) -> list[dict]:
        placeholders, params = self._account_where(account_ids)
        filters = [f"trading_account_id IN ({placeholders})"]
        if start is not None:
            filters.append("executed_at>=:start")
            params["start"] = start
        if end is not None:
            filters.append("executed_at<:end")
            params["end"] = end
        rows = conn.run(f"""SELECT trading_account_id,mt5_deal_ticket,mt5_order_ticket,
            mt5_position_id,symbol,deal_type,entry_type,is_trading_deal,volume,price,
            profit,commission,swap,fee,executed_at FROM trading_deals
            WHERE {' AND '.join(filters)} ORDER BY executed_at,mt5_deal_ticket""", **params)
        keys = ("trading_account_id", "mt5_deal_ticket", "mt5_order_ticket", "mt5_position_id",
                "symbol", "deal_type", "entry_type", "is_trading_deal", "volume", "price",
                "profit", "commission", "swap", "fee", "executed_at")
        return [dict(zip(keys, row)) for row in rows]

    def _fetch_behavior_events(self, conn, account_ids: list[int], start=None) -> list[dict]:
        placeholders, params = self._account_where(account_ids)
        filters = [f"trading_account_id IN ({placeholders})"]
        if start is not None:
            filters.append("observed_at>=:start")
            params["start"] = start
        rows = conn.run(f"""SELECT trading_account_id,entity_type,entity_id,event_type,
            changed_fields,previous_state,current_state,observed_at FROM trading_mt5_events
            WHERE {' AND '.join(filters)} ORDER BY observed_at,id""", **params)
        keys = ("trading_account_id", "entity_type", "entity_id", "event_type",
                "changed_fields", "previous_state", "current_state", "observed_at")
        result = []
        for row in rows:
            item = dict(zip(keys, row))
            for key in ("changed_fields", "previous_state", "current_state"):
                if isinstance(item[key], str):
                    item[key] = json.loads(item[key])
            result.append(item)
        return result

    def calendar(self, user_id: str, scope: str, month: str, timezone_name: str) -> dict:
        if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", month):
            raise ValueError("Mois invalide.")
        timezone_name = validate_timezone(timezone_name)
        year, month_number = map(int, month.split("-"))
        local_start = datetime(year, month_number, 1, tzinfo=ZoneInfo(timezone_name))
        local_end = (local_start.replace(year=year + 1, month=1) if month_number == 12
                     else local_start.replace(month=month_number + 1))
        conn = self.get_conn()
        try:
            account_ids, currency = self._scope_account_ids(conn, user_id, scope)
            # Pull one bounded month plus older entry legs for positions closed in it.
            month_deals = self._fetch_deals(conn, account_ids, local_start.astimezone(timezone.utc), local_end.astimezone(timezone.utc))
            position_ids = {int(row.get("mt5_position_id") or 0) for row in month_deals if row.get("entry_type") in {"OUT", "OUT_BY", "INOUT"}}
            all_deals = month_deals
            if position_ids:
                placeholders, params = self._account_where(account_ids)
                pos_params = {f"position_{i}": value for i, value in enumerate(sorted(position_ids))}
                pos_list = ",".join(f":position_{i}" for i in range(len(pos_params)))
                rows = conn.run(f"""SELECT trading_account_id,mt5_deal_ticket,mt5_order_ticket,
                    mt5_position_id,symbol,deal_type,entry_type,is_trading_deal,volume,price,
                    profit,commission,swap,fee,executed_at FROM trading_deals
                    WHERE trading_account_id IN ({placeholders}) AND mt5_position_id IN ({pos_list})
                    AND executed_at<:end ORDER BY executed_at,mt5_deal_ticket""",
                    **params, **pos_params, end=local_end.astimezone(timezone.utc))
                keys = ("trading_account_id", "mt5_deal_ticket", "mt5_order_ticket", "mt5_position_id",
                        "symbol", "deal_type", "entry_type", "is_trading_deal", "volume", "price",
                        "profit", "commission", "swap", "fee", "executed_at")
                prior = [dict(zip(keys, row)) for row in rows]
                by_ticket = {(row["trading_account_id"], row["mt5_deal_ticket"]): row for row in prior + month_deals}
                all_deals = list(by_ticket.values())
            result = calendar_summary(all_deals, timezone_name, month)
            result["currency"] = currency
            result["timezone"] = timezone_name
            account_ph, balance_params = self._account_where(account_ids)
            current_balance = Decimal(str(conn.run(f"""SELECT COALESCE(SUM(balance),0)
                FROM trading_accounts WHERE id IN ({account_ph})""", **balance_params)[0][0] or 0))
            month_change = Decimal(str(result["summary"]["netPnl"]))
            opening_balance = current_balance - month_change
            result["summary"]["returnPct"] = (
                round(float(Decimal(str(result["summary"]["netPnl"])) / abs(opening_balance) * 100), 2)
                if opening_balance else None
            )
            return result
        finally:
            conn.close()

    def day(self, user_id: str, scope: str, date_value: str, timezone_name: str) -> dict:
        try:
            local_date = datetime.strptime(date_value, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError("Date invalide.") from exc
        timezone_name = validate_timezone(timezone_name)
        tz = ZoneInfo(timezone_name)
        start = datetime.combine(local_date, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
        end = (datetime.combine(local_date, datetime.min.time(), tzinfo=tz) + timedelta(days=1)).astimezone(timezone.utc)
        conn = self.get_conn()
        try:
            account_ids, currency = self._scope_account_ids(conn, user_id, scope)
            day_deals = self._fetch_deals(conn, account_ids, start, end)
            position_ids = sorted({int(row.get("mt5_position_id") or 0) for row in day_deals if row.get("entry_type") in {"OUT", "OUT_BY", "INOUT"}} - {0})
            all_rows = day_deals
            if position_ids:
                account_ph, params = self._account_where(account_ids)
                pos_params = {f"position_{i}": value for i, value in enumerate(position_ids)}
                pos_ph = ",".join(f":position_{i}" for i in range(len(position_ids)))
                rows = conn.run(f"""SELECT trading_account_id,mt5_deal_ticket,mt5_order_ticket,
                    mt5_position_id,symbol,deal_type,entry_type,is_trading_deal,volume,price,
                    profit,commission,swap,fee,executed_at FROM trading_deals
                    WHERE trading_account_id IN ({account_ph}) AND mt5_position_id IN ({pos_ph})
                    AND executed_at<:end ORDER BY executed_at,mt5_deal_ticket""", **params, **pos_params, end=end)
                keys = ("trading_account_id", "mt5_deal_ticket", "mt5_order_ticket", "mt5_position_id",
                        "symbol", "deal_type", "entry_type", "is_trading_deal", "volume", "price",
                        "profit", "commission", "swap", "fee", "executed_at")
                all_rows = [dict(zip(keys, row)) for row in rows]
            matched_exit_keys = set()
            all_trades = reconstruct_positions(all_rows, matched_exit_keys=matched_exit_keys)
            positions = [position for position in all_trades
                         if position["closed_at"].astimezone(tz).date() == local_date]
            verified_day = next(
                (
                    item for item in calendar_summary_from_trades(
                        all_rows, all_trades, timezone_name,
                        local_date.strftime("%Y-%m"), matched_exit_keys=matched_exit_keys,
                    )["days"]
                    if item["date"] == date_value
                ),
                {"netPnl": 0, "trades": 0, "wins": 0, "losses": 0, "unmatched": 0},
            )
            pnl = Decimal(str(verified_day["netPnl"]))
            wins = int(verified_day["wins"])
            losses = int(verified_day["losses"])
            gross_profit = sum((item["net_pnl"] for item in positions if item["net_pnl"] > 0), Decimal("0"))
            gross_loss = sum((item["net_pnl"] for item in positions if item["net_pnl"] < 0), Decimal("0"))
            fees = sum((Decimal(str(row.get("commission") or 0)) + Decimal(str(row.get("swap") or 0)) + Decimal(str(row.get("fee") or 0)) for row in day_deals), Decimal("0"))
            return {
                "date": date_value, "currency": currency, "timezone": timezone_name,
                "summary": {
                    "netPnl": round(float(pnl), 2), "trades": int(verified_day["trades"]),
                    "deals": len(day_deals),
                    "wins": wins, "losses": losses,
                    "winRate": round(100 * wins / (wins + losses), 2) if wins + losses else 0,
                    "volume": round(float(sum((item["volume"] for item in positions), Decimal("0"))), 2),
                    "grossProfit": round(float(gross_profit), 2), "grossLoss": round(float(gross_loss), 2),
                    "fees": round(float(fees), 2),
                    "profitFactor": (
                        round(float(gross_profit / abs(gross_loss)), 2)
                        if gross_loss and not int(verified_day.get("unmatched") or 0) else None
                    ),
                    "dataComplete": int(verified_day.get("unmatched") or 0) == 0,
                },
                "trades": [self._serialize_trade(item, tz) for item in reversed(positions)],
            }
        finally:
            conn.close()

    @staticmethod
    def _serialize_trade(item: dict, tz: ZoneInfo) -> dict:
        return {
            "positionId": item["position_id"], "symbol": item["symbol"], "direction": item["direction"],
            "volume": round(float(item["volume"]), 4),
            "entryPrice": _float(item["entry_price"]), "exitPrice": _float(item["exit_price"]),
            "openedAt": item["opened_at"].astimezone(tz).isoformat(),
            "closedAt": item["closed_at"].astimezone(tz).isoformat(),
            "durationSeconds": item["duration_seconds"], "netPnl": round(float(item["net_pnl"]), 2),
            "fees": round(float(item["fees"]), 2), "deals": item["deals"],
        }

    def stats(self, user_id: str, scope: str, timezone_name: str) -> dict:
        timezone_name = validate_timezone(timezone_name)
        conn = self.get_conn()
        try:
            account_ids, currency = self._scope_account_ids(conn, user_id, scope)
            deals = self._fetch_deals(conn, account_ids)
            result = performance_stats(deals, timezone_name)
            result["currency"] = currency
            account_ph, params = self._account_where(account_ids)
            balances = conn.run(f"""SELECT COALESCE(SUM(balance),0),COALESCE(SUM(equity),0)
                FROM trading_accounts WHERE id IN ({account_ph})""", **params)[0]
            result["balance"] = round(float(balances[0] or 0), 2)
            result["equity"] = round(float(balances[1] or 0), 2)
            opening_balance = Decimal(str(balances[0] or 0)) - Decimal(str(result["netPnl"] or 0))
            if opening_balance > 0:
                result["maxDrawdownPct"] = round(
                    float(Decimal(str(result.get("maxDrawdown") or 0)) / opening_balance * 100), 2
                )
            else:
                result["maxDrawdownPct"] = None
            return result
        finally:
            conn.close()

    def overview(self, user_id: str, scope: str, month: str, timezone_name: str) -> dict:
        """Build the complete first screen from one database read.

        The previous browser path fetched the same account history three times
        for stats, calendar and curve. Keeping this computation together makes
        the initial render both faster and internally consistent.
        """
        if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", month):
            raise ValueError("Mois invalide.")
        timezone_name = validate_timezone(timezone_name)
        conn = self.get_conn()
        try:
            account_ids, currency = self._scope_account_ids(conn, user_id, scope)
            deals = self._fetch_deals(conn, account_ids)
            account_ph, params = self._account_where(account_ids)
            balances = conn.run(f"""SELECT COALESCE(SUM(balance),0),COALESCE(SUM(equity),0)
                FROM trading_accounts WHERE id IN ({account_ph})""", **params)[0]
        finally:
            conn.close()

        matched_exit_keys = set()
        trades = reconstruct_positions(deals, matched_exit_keys=matched_exit_keys)
        trading_deal_count = sum(1 for row in deals if bool(row.get("is_trading_deal", False)))
        stats = performance_stats_from_trades(trades, trading_deal_count, timezone_name)
        stats["currency"] = currency
        stats["balance"] = round(float(balances[0] or 0), 2)
        stats["equity"] = round(float(balances[1] or 0), 2)
        opening_balance = Decimal(str(balances[0] or 0)) - Decimal(str(stats["netPnl"] or 0))
        stats["maxDrawdownPct"] = (
            round(float(Decimal(str(stats.get("maxDrawdown") or 0)) / opening_balance * 100), 2)
            if opening_balance > 0 else None
        )

        calendar = calendar_summary_from_trades(
            deals, trades, timezone_name, month, matched_exit_keys=matched_exit_keys
        )
        calendar["currency"] = currency
        calendar["timezone"] = timezone_name
        month_change = Decimal(str(calendar["summary"]["netPnl"]))
        month_opening_balance = Decimal(str(balances[0] or 0)) - month_change
        calendar["summary"]["returnPct"] = (
            round(float(month_change / abs(month_opening_balance) * 100), 2)
            if month_opening_balance else None
        )
        equity = {
            "currency": currency,
            "timezone": timezone_name,
            "points": performance_curve_points(trades, timezone_name),
            "tradeCount": len(trades),
        }
        return {"stats": stats, "calendar": calendar, "equity": equity}

    def trades(self, user_id: str, scope: str, timezone_name: str, limit: int = 100) -> dict:
        timezone_name = validate_timezone(timezone_name)
        tz = ZoneInfo(timezone_name)
        limit = max(1, min(int(limit), 250))
        conn = self.get_conn()
        try:
            account_ids, currency = self._scope_account_ids(conn, user_id, scope)
            deals = self._fetch_deals(conn, account_ids)
        finally:
            conn.close()
        positions = reconstruct_positions(deals)
        return {
            "currency": currency,
            "timezone": timezone_name,
            "trades": [self._serialize_trade(item, tz) for item in reversed(positions[-limit:])],
            "total": len(positions),
        }

    def equity_curve(self, user_id: str, scope: str, timezone_name: str) -> dict:
        timezone_name = validate_timezone(timezone_name)
        conn = self.get_conn()
        try:
            account_ids, currency = self._scope_account_ids(conn, user_id, scope)
            deals = self._fetch_deals(conn, account_ids)
        finally:
            conn.close()
        trades = reconstruct_positions(deals)
        return {
            "currency": currency,
            "timezone": timezone_name,
            "points": performance_curve_points(trades, timezone_name),
            "tradeCount": len(trades),
        }

    def analytics(self, user_id: str, scope: str, timezone_name: str) -> dict:
        timezone_name = validate_timezone(timezone_name)
        conn = self.get_conn()
        try:
            account_ids, currency = self._scope_account_ids(conn, user_id, scope)
            deals = self._fetch_deals(conn, account_ids)
        finally:
            conn.close()
        result = analytics_breakdown(deals, timezone_name)
        result["currency"] = currency
        return result
