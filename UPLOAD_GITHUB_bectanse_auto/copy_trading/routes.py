"""Configuration-only protocol with a separate worker secret and replay protection."""

import os
import hmac
import secrets
from functools import wraps

from flask import jsonify, request, session

from trading_journal.entitlements import academy_membership_state
from trading_journal.security import verify_worker_request
from . import enabled
from .service import decoded


def register_copy_routes(app, service, login_required):
    @app.get("/api/copy-trading/status")
    @login_required
    def copy_trading_status():
        from .client_status import LABELS, MESSAGES, status

        if not enabled():
            response = jsonify(ok=False)
            response.status_code = 404
        else:
            try:
                code = session["member_code"]
                conn = service.get_conn()
                try:
                    members = conn.run(
                        "SELECT to_jsonb(m) FROM members m WHERE code=:code", code=code
                    )
                    member = decoded(members[0][0]) if members else None
                    if not academy_membership_state(member)[0]:
                        response = jsonify(ok=False, locked=True, error="Accès Académie requis.")
                        response.status_code = 403
                        response.headers["Cache-Control"] = "no-store, private"
                        return response
                    current = status(conn, code, reset_objective_latch=False)
                finally:
                    conn.close()
                running = (current.get("state") == "ACTIVE"
                           and current.get("connected") is True
                           and current.get("execution_enabled") is True)
                reason = current.get("reason")
                if not isinstance(reason, str) or (reason not in MESSAGES and reason not in LABELS):
                    reason = "EXECUTION_NOT_CONFIRMED"
                response = jsonify(
                    ok=True,
                    operational_readiness="READY" if running else "NOT_READY",
                    operational_blockers=[] if running else [reason],
                    activation_confirmed=current.get("activation_confirmed") is True,
                    copy_requested=current.get("copy_requested") is True,
                    connected=current.get("connected") is True,
                    execution_enabled=running,
                )
            except Exception as error:
                app.logger.warning("Copy trading status unavailable (%s)", type(error).__name__)
                response = jsonify(ok=False, error="État Copy Trading momentanément indisponible.")
                response.status_code = 503
        response.headers["Cache-Control"] = "no-store, private"
        return response

    @app.route("/api/copy/configuration", methods=["GET"])
    @login_required
    def copy_configuration_status():
        if not enabled():
            return jsonify({"ok": False}), 404
        try:
            session.setdefault("copy_member_csrf",secrets.token_urlsafe(32))
            response=jsonify(ok=True, csrf=session["copy_member_csrf"], **service.status(session["member_code"]))
            response.headers["Cache-Control"]="no-store"
            return response
        except Exception:
            app.logger.exception("Copy configuration status failed")
            return jsonify(ok=False, error="Configuration momentanément indisponible."), 503

    @app.post('/api/copy/activation')
    @login_required
    def copy_member_activation():
        if not enabled():return jsonify(ok=False),404
        token=session.get('copy_member_csrf','')
        if not token or not hmac.compare_digest(token,request.headers.get('X-CSRF-Token','')):
            return jsonify(ok=False,error='Rechargez la page pour confirmer votre session.'),403
        conn=service.get_conn()
        try:
            from .member_activation import command
            result=command(conn,session['member_code'],request.get_json(silent=True))
            response=jsonify(result);response.headers['Cache-Control']='no-store'
            return response,200 if result['ok'] else 409
        except ValueError as e:
            conn.run('INSERT INTO copy_admin_events(action,target,actor) VALUES(:a,:m,:actor)',
                     a='REAL_MEMBER_COMMAND_REFUSED',m=session['member_code'],actor='member:'+session['member_code'])
            return jsonify(ok=False,error=str(e)),409
        except Exception:return jsonify(ok=False,error='Service indisponible. Aucun démarrage confirmé.'),503
        finally:conn.close()

    def worker_guard(function, *, secret_name='COPY_CONFIG_WORKER_SECRET', node_name=None):
        @wraps(function)
        def wrapped(*args, **kwargs):
            if not enabled():
                return jsonify(ok=False), 404
            secret = os.environ.get(secret_name, "")
            data = request.get_json(silent=True)
            worker = request.headers.get("X-MT5-Worker-ID", "")
            nonce = request.headers.get("X-MT5-Nonce", "")
            if (len(secret) < 32 or not isinstance(data, dict) or not 1 <= len(worker) <= 100
                    or (node_name and worker != os.environ.get(node_name,''))
                    or data.get("worker_id") != worker or not 16 <= len(nonce) <= 128
                    or not verify_worker_request(secret, request.method, request.path,
                        request.headers.get("X-MT5-Timestamp", ""), request.get_data(cache=True),
                        request.headers.get("X-MT5-Signature", ""), nonce=nonce)):
                return jsonify(ok=False), 401
            try:
                if not service.accept_nonce(nonce):
                    return jsonify(ok=False), 401
                return function(worker, data, *args, **kwargs)
            except ValueError as error:
                return jsonify(ok=False, error=str(error)), 409
            except Exception:
                app.logger.exception("Copy configuration worker request failed")
                return jsonify(ok=False, error="Service indisponible."), 503
        return wrapped

    def real_worker_guard(function):
        return worker_guard(function,secret_name='COPY_REAL_PREPARATION_SECRET',node_name='COPY_REAL_PREPARATION_NODE')

    @app.get('/api/copy/execution')
    @login_required
    def real_execution_status():
        if not enabled():return jsonify(ok=False),404
        from .real_control import state
        conn=service.get_conn()
        try:
            response=jsonify(ok=True,**state(conn,session['member_code']))
            response.headers['Cache-Control']='no-store'
            return response
        finally:conn.close()

    @app.post('/internal/copy/real/target-followup')
    @real_worker_guard
    def real_target_followup(worker, data):
        from .target_followup import handle
        conn=service.get_conn()
        try:
            response=jsonify(ok=True,result=handle(conn,worker,data))
            response.headers['Cache-Control']='no-store'
            return response
        finally:conn.close()

    @app.post('/internal/copy/real/guardian')
    @real_worker_guard
    def guardian_sample(worker,data):
        from .guardian import ingest
        if set(data)!={'worker_id','sample'} or data['worker_id']!=worker:
            return jsonify(ok=False),400
        c=service.get_conn()
        try:return jsonify(ok=True,**ingest(c,data))
        finally:c.close()

    @app.post('/internal/copy/real/fleet-followup')
    @real_worker_guard
    def real_fleet_followup(worker, data):
        from .fleet_followup import handle
        conn = service.get_conn()
        try:
            response = jsonify(ok=True, result=handle(conn, worker, data))
            response.headers['Cache-Control'] = 'no-store'
            return response
        finally:
            conn.close()

    @app.post('/internal/copy/real/news-calendar/publish')
    @real_worker_guard
    def real_news_calendar_publish(worker, data):
        # Public calendar only, nevertheless bounded and authenticated because
        # it changes the entry filter used by live copy execution.
        if request.content_length is None or request.content_length > 2_100_000:
            return jsonify(ok=False), 413
        from .economic_news import ingest
        result = ingest(data.get('rows'), observed_at=data.get('observed_at'),
                        source='VPS_RELAY:' + worker)
        response = jsonify(ok=True, result=result)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.post('/internal/copy/real/execution/<action>')
    @real_worker_guard
    def real_execution_protocol(worker,data,**kwargs):
        from . import real_control
        action=request.view_args['action']
        if action not in {'poll','reserve','report','abandon'}:return jsonify(ok=False),404
        conn=service.get_conn()
        try:
            extra={'observation_key':os.environ['COPY_REAL_PREPARATION_SECRET'].encode()} if action in {'report','reserve'} else {}
            try:result=getattr(real_control,action)(conn,worker,data,**extra)
            except ValueError:
                conn.run('INSERT INTO copy_admin_events(action,target,actor) VALUES(:a,:m,:actor)',
                         a='REAL_EXECUTION_'+action.upper()+'_REFUSED',m=str(data.get('member_code',''))[:100],actor='worker:'+worker)
                raise
            response=jsonify(ok=True,result=result);response.headers['Cache-Control']='no-store'
            return response
        finally:conn.close()

    @app.post('/internal/copy/real/preflight/<action>')
    @real_worker_guard
    def real_preflight_protocol(worker,data,**kwargs):
        from . import preflight_transport
        action=request.view_args['action']
        if action not in {'publish','approved'}:return jsonify(ok=False),404
        if request.content_length is None or request.content_length>2_100_000:return jsonify(ok=False),413
        conn=service.get_conn()
        try:
            response=jsonify(ok=True,result=getattr(preflight_transport,action)(conn,worker,data))
            response.headers['Cache-Control']='no-store'
            return response
        finally:conn.close()

    @app.route("/internal/copy/configurations/claim", methods=["POST"])
    @worker_guard
    def copy_configuration_claim(worker, data):
        return jsonify(ok=True, job=service.claim(worker))

    @app.post('/internal/copy/real/preparation/claim')
    @real_worker_guard
    def real_preparation_claim(worker, data):
        if worker != os.environ.get('COPY_REAL_PREPARATION_NODE', ''):
            return jsonify(ok=False),403
        from .real_preparation import claim_plan
        role=data.get('role','preparation')
        if role not in {'preparation','executor'}:
            return jsonify(ok=False),400
        from .preparation_protocol import supported_observation_modes
        try:modes=supported_observation_modes(data.get('observation_modes'))
        except ValueError:return jsonify(ok=False),400
        activation_queue=data.get('activation_queue',False)
        if type(activation_queue) is not bool or (activation_queue and (role!='executor' or data.get('member_code') is not None or modes!=(0,2))):
            return jsonify(ok=False),400
        from trading_journal.security import CredentialCipher, EncryptedCredential
        def decrypt(values, account, code):
            return CredentialCipher.from_environment().decrypt(
                EncryptedCredential(*(bytes(v) for v in values)), f'trading-account:{account}:{code}')
        conn=service.get_conn()
        try:
            response=jsonify(ok=True,plan=claim_plan(conn,decrypt,data.get('member_code'),role=role,observation_modes=modes,activation_queue=activation_queue))
            response.headers['Cache-Control']='no-store'
            return response
        finally:conn.close()

    @app.post('/internal/copy/real/preparation/report')
    @real_worker_guard
    def real_preparation_report(worker, data):
        if worker != os.environ.get('COPY_REAL_PREPARATION_NODE', ''):
            return jsonify(ok=False),403
        from .real_preparation import accept_observation
        demo_execution=data.get('demo_execution',False)
        discover_mode=data.get('discover_mode',False)
        master_transition=data.get('master_transition',False)
        if any(type(v) is not bool for v in (demo_execution,discover_mode,master_transition)):
            return jsonify(ok=False),400
        conn=service.get_conn()
        try:
            result=accept_observation(conn,worker,data['job'],data['observation'],
                                      os.environ['COPY_REAL_PREPARATION_SECRET'].encode(),
                                      demo_execution=demo_execution,discover_mode=discover_mode,master_transition=master_transition)
            return jsonify(ok=True,**result)
        finally:conn.close()

    @app.post('/internal/copy/real/preparation/idle')
    @real_worker_guard
    def real_preparation_idle(worker, data):
        if worker != os.environ.get('COPY_REAL_PREPARATION_NODE', ''):
            return jsonify(ok=False),403
        from .real_control import release_idle
        conn=service.get_conn()
        try:
            return jsonify(ok=True,released=release_idle(conn,worker,data))
        finally:
            conn.close()

    @app.post('/internal/copy/real/preparation/heartbeat')
    @real_worker_guard
    def real_preparation_heartbeat(worker, data):
        from .onboarding_server import preparation_binding, renew_preparation_lease
        if worker != os.environ.get('COPY_REAL_PREPARATION_NODE', ''):
            return jsonify(ok=False),403
        try:
            binding = preparation_binding(data.get('job'))
        except ValueError:
            return jsonify(ok=False), 400
        conn = service.get_conn()
        try:
            # Renew only this preparation owner within its bounded startup window.
            # Execution authority and activation confirmations are unchanged.
            return jsonify(ok=True, renewed=renew_preparation_lease(conn, binding))
        finally:
            conn.close()

    @app.post('/internal/copy/real/preparation/failed')
    @real_worker_guard
    def real_preparation_failed(worker, data):
        from .onboarding_server import complete, preparation_binding
        from .preparation_protocol import PREPARATION_FAILURE_CODES
        reason = data.get('reason')
        if not isinstance(reason, str) or reason not in PREPARATION_FAILURE_CODES:
            return jsonify(ok=False), 400
        try:
            binding = preparation_binding(data.get('job'))
        except ValueError:
            return jsonify(ok=False), 400
        conn = service.get_conn()
        try:
            return jsonify(ok=complete(conn, binding, reason))
        finally:
            conn.close()

    @app.route("/internal/copy/configurations/ack", methods=["POST"])
    @worker_guard
    def copy_configuration_ack(worker, data):
        return jsonify(ok=True, **service.acknowledge(worker, data))
