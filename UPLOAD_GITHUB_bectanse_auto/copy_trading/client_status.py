"""Read-only onboarding projection from existing persistent records.

No new lifecycle table, admission decision, command or financial side effect.
Execution remains exclusively governed by real_control and its native executor.
"""
from datetime import datetime, timezone
import time
from .service import decoded
from .version_continuity import carries_confirmation
from .onboarding_server import status as preparation_status, LABELS
from .real_control import current, state, eligibility, OBSERVATION_ONLY_REASON

MESSAGES={
 'ACTIVATION_TIMEOUT':'Le moteur n’a pas terminé l’activation. Son diagnostic est disponible dans l’administration.',
 'EXECUTION_DISABLED_BY_OPERATOR':'Compte MT5 connecté. Exécution des copies suspendue en production.',
 'EXECUTOR_MAINTENANCE':'Le moteur de copie est temporairement en maintenance.',
 'NEWS_HIGH_IMPACT_WINDOW':'Nouvelles entrées suspendues pendant une annonce majeure. Reprise automatique après la fenêtre de 15 minutes.',
 'TERMINAL_CONNECTION_FAILED':'MT5 ne répond pas. Le diagnostic de connexion est disponible dans l’administration.',
 'TERMINAL_AUTH_FAILED':'Authentification MT5 refusée. Vérifiez les identifiants dans le compte concerné.',
 'CHECK_UNAVAILABLE':'Vérification MT5 indisponible. Le système relancera une vérification bornée.',
 'NEWS_CALENDAR_UNAVAILABLE':'Calendrier économique temporairement indisponible. Les positions copiées restent gérées.',
 'RISK_STOP_LOSS_REQUIRED':'Le calcul du risque en pourcentage nécessite un stop-loss valide sur le signal du maître.',
 'VOLUME_BELOW_MINIMUM':'Le volume calculé est inférieur au minimum du courtier. Le réglage Lot minimum peut être utilisé dans la limite de votre plafond.',
 'UNSUPPORTED_LOT_MODE':'Le mode de calcul des lots choisi n’est pas encore pris en charge. Sélectionnez Lots fixes ou Lot par symbole.',
 'REQUESTED_VOLUME_NOT_EXECUTABLE':'Le volume choisi ne respecte pas le minimum, le maximum ou le pas de lot du courtier.',
 'CONFIGURATION_REQUIRED':'Enregistrez votre compte MT5 et ses paramètres.',
 'REAL_ACCOUNT_REQUIRED':'MT5 confirme un compte démo ou concours. Ce compte ne peut pas utiliser le parcours de copie réelle.',
 'MASTER_CHANGED':'Choisissez un maître ou faites vérifier le rattachement.',
 'ADMIN_PERMISSION_REQUIRED':'Le rattachement attend la validation de l’administration.',
 'CONNECTION_EVIDENCE_REQUIRED':'Le serveur attend la confirmation de connexion MT5.',
 'CONNECTION_EVIDENCE_STALE_OR_CHANGED':'Le moteur attend un nouveau relevé MT5.',
 'OPERATIONAL_RELEASE_REQUIRED':'Synchronisation technique en cours : la connexion MT5 est établie et le moteur renouvelle sa validation des nouvelles entrées.',
 'OBJECTIVE_MANUAL_RESUME_REQUIRED':'Une protection financière suspend les nouvelles copies.',
 'OBJECTIVE_STILL_REACHED':'Le seuil financier est toujours atteint. La reprise est refusée.',
 'OBJECTIVE_RECHECK_PENDING':'Les nouveaux réglages financiers attendent un relevé MT5 récent.',
 'TERMINAL_EXECUTION_NOT_READY':'Le compte est connecté. MT5 signale une restriction de trading sur le compte ou le terminal.',
 'MEMBERSHIP_INACTIVE':'L’accès à l’Académie est inactif. La copie ne peut pas démarrer.',
}

ACTIVATION_TIMEOUT_SECONDS=120
JOURNAL_EVIDENCE_MAX_AGE_SECONDS=90

PROTECTION_MESSAGES={
    'DRAWDOWN_LOSS_REACHED':'Protection de perte sur le solde. Le moteur applique la limite de perte configurée pour le solde.',
    'DRAWDOWN_GAIN_REACHED':'Protection de gain sur le solde. Le moteur applique le seuil de gain configuré pour le solde.',
    'GAIN_TARGET_REACHED':'Objectif de gain atteint pour la période configurée.',
    'LOSS_LIMIT_REACHED':'Limite de perte atteinte pour la période configurée.',
}


def activation_timed_out(preparation, started_at=None, now=None):
    """True only for a real, still-pending ON older than the stated limit."""
    marker=started_at or (preparation or {}).get('updated_at')
    if not marker:
        return False
    try:
        updated=marker if isinstance(marker,datetime) else datetime.fromisoformat(marker.replace('Z','+00:00'))
        if updated.tzinfo is None:
            updated=updated.replace(tzinfo=timezone.utc)
        age=(time.time() if now is None else now)-updated.timestamp()
    except (TypeError,ValueError,AttributeError):
        return False
    return age>=ACTIVATION_TIMEOUT_SECONDS

def journal_connection(conn, code, account, payload):
    """A recent signed Journal sync confirms connection, never copy admission."""
    login, server = payload.get('login'), payload.get('server')
    if not login or not server:
        return None
    rows = conn.run("""SELECT a.account_type,a.last_telemetry_at
      FROM trading_accounts a
      WHERE a.id=:account AND a.user_id=:code AND a.login::text=:login
        AND a.server=:server AND a.provider='MT5' AND a.platform='MT5'
        AND a.status IN ('SYNCED','SYNCING')
        AND a.last_telemetry_at BETWEEN NOW()-(:max_age*INTERVAL '1 second') AND NOW()
        AND EXISTS (SELECT 1 FROM trading_sync_events e
          WHERE e.trading_account_id=a.id AND e.event_name='sync_success'
          AND e.created_at=a.last_telemetry_at)""",
        account=account, code=code, login=str(login), server=server,
        max_age=JOURNAL_EVIDENCE_MAX_AGE_SECONDS)
    if not rows:
        return None
    native_mode, observed = rows[0]
    mode = {'0':'DEMO','DEMO':'DEMO','2':'REAL','REAL':'REAL','1':'CONTEST','CONTEST':'CONTEST'}
    return {'mode':mode.get(str(native_mode).upper()), 'observed_at':observed.isoformat()}


def registered_status():
    """Public status for an unconfigured member; no execution authority."""
    return dict(state='REGISTERED',message=MESSAGES['CONFIGURATION_REQUIRED'],
                execution_enabled=False,can_activate=False,can_resume=False,
                activation_confirmed=False, copy_requested=False,
                connected=False,account_mode=None,connection_source=None,reason='CONFIGURATION_REQUIRED')


def status(conn,code,*,reset_objective_latch=True):
    result=registered_status()
    try:a,v,p,_=current(conn,code)
    except ValueError:return result
    result.update(account_id=a,version=v)
    owned=conn.run("SELECT 1 FROM trading_accounts WHERE id=:a AND user_id=:m",a=a,m=code)
    if not owned:
        return {**result,'state':'BLOCKED','reason':'ACCOUNT_IDENTITY_CHANGED','message':LABELS['ACCOUNT_IDENTITY_CHANGED']}
    from .real_preparation import public_observation
    connection=public_observation(conn,code,a,v)
    copy_connected=bool(connection and connection['connected'])
    journal=None if copy_connected else journal_connection(conn,code,a,p)
    connected=copy_connected or journal is not None
    result.update(connected=connected,account_mode=connection.get('account_mode') if copy_connected else (journal or {}).get('mode'),
                  connection_source='COPY_TERMINAL' if copy_connected else 'JOURNAL_MT5' if journal else None)
    control=state(conn,code,reset_objective_latch=reset_objective_latch)
    result['control']=control
    activation_expired=control.get('activation_expired') is True
    consent_confirmed=carries_confirmation(conn,code,control,a,v,p)
    requested=control.get('desired')=='ACTIVE'
    from .native_confirmation import confirmed
    result.update(activation_confirmed=confirmed(conn,code,a,v,p,consent_confirmed),
                  copy_requested=requested)
    pending_message='Activation enregistrée. Le moteur prépare la connexion MT5.'
    # Historical risk latch must remain visible even while desired=STOPPED.
    from .protection_recheck import can_recheck,current_latch
    latch=current_latch(conn,code)
    if latch is not None:
        # Offering a request never clears the latch; server rechecks every gate.
        from .financial_objective import evaluate
        from .demo_policy import SafetyError
        result['can_resume']=can_recheck(latch,p['settings'])
        try:
            rows=conn.run('SELECT payload FROM copy_real_observations WHERE member_code=:m AND account_id=:a AND version=:v',m=code,a=a,v=v)
            if rows and copy_connected and not evaluate(p['settings'],decoded(rows[0][0]),time.time())['blocked']:
                result['can_resume']=True
        except (SafetyError,ValueError,TypeError,KeyError):pass
        if (latch.get('settings_recheck_version')==v and
            (control.get('desired')=='ACTIVE' or (control.get('desired')=='PAUSED' and latch.get('resume_requested_version')!=v))):
            return {**result,'state':'BLOCKED_RISK','reason':'OBJECTIVE_RECHECK_PENDING',
                    'message':MESSAGES['OBJECTIVE_RECHECK_PENDING']}
        reason=latch.get('settings_checked_reason') if latch.get('settings_checked_version')==v else latch.get('reason')
        return {**result,'state':'BLOCKED_RISK','reason':'OBJECTIVE_MANUAL_RESUME_REQUIRED',
                'message':PROTECTION_MESSAGES.get(reason,MESSAGES['OBJECTIVE_MANUAL_RESUME_REQUIRED'])}
    if copy_connected and control.get('observation_only') is True:
        message=reason_message(OBSERVATION_ONLY_REASON)
        if consent_confirmed and requested:
            return {**result,'state':'BLOCKED','reason':OBSERVATION_ONLY_REASON,'message':message}
        return {**result,'state':'CONNECTED','reason':OBSERVATION_ONLY_REASON,'message':message}
    prep=preparation_status(conn,code)
    if prep is not None and prep.get('version') != v:
        prep=None
    try:
        eligibility(conn,code,reset_objective_latch=reset_objective_latch)
        reason=None
    except (ValueError,RuntimeError) as error:
        reason=str(error)
    reason=reason or control.get('reason')
    if requested and reason=='MASTER_CHANGED':
        from .master_transition import candidate as automatic_master_candidate
        try:
            automatic_master_candidate(conn,dict(code=code,account=a,version=v),p)
        except ValueError:
            pass
        else:
            job_reason=(prep or {}).get('reason')
            if job_reason in {'TERMINAL_AUTH_FAILED','CREDENTIAL_UNAVAILABLE','ACCOUNT_DISCONNECTED'}:
                return {**result,'state':'BLOCKED','reason':job_reason,'message':reason_message(job_reason)}
            if job_reason in {'MASTER_TRANSITION_NATIVE_FLAT_REQUIRED','MASTER_TRANSITION_UNSETTLED_OPERATION'}:
                return {**result,'state':'RECONCILING','reason':job_reason,
                        'message':'Le moteur rapproche les positions et ordres existants avant le changement de maître.'}
            return {**result,'state':'ACTIVATION_PENDING','reason':'MASTER_TRANSITION_PENDING',
                    'message':'Rattachement automatique au maître en cours. Votre choix ON est conservé.'}
    if control.get('execution_enabled') is True and reason is None:
        return {**result,'state':'ACTIVE','reason':None,
                'message':'Copie active.', 'execution_enabled':True}
    if consent_confirmed and not requested and reason is None:
        return {**result,'state':'PAUSED','reason':None,
                'message':'Nouvelles entrées en pause. Le moteur conserve le suivi des copies sous réserve des autorisations MT5.',
                'can_activate':True}
    if consent_confirmed and requested:
        if reason and reason.startswith('OBJECTIVE_'):
            return {**result,'state':'BLOCKED_RISK','reason':reason,'message':reason_message(reason)}
        if control.get('pending_operations'):
            return {**result,'state':'RECONCILING','reason':reason,
                    'message':'Activation confirmée. Le moteur vérifie une exécution auprès de MT5.'}
        recoverable={None,'OPERATIONAL_RELEASE_REQUIRED','CONNECTION_EVIDENCE_REQUIRED',
                     'CONNECTION_EVIDENCE_STALE_OR_CHANGED','QUALIFICATION_CHANGED','SESSION_STALE',
                     'EXECUTOR_MAINTENANCE','CHECK_UNAVAILABLE','TERMINAL_CONNECTION_FAILED'}
        if reason in recoverable:
            action=(prep or {}).get('reason')
            if action == 'TERMINAL_AUTH_FAILED':
                return {**result,'state':'BLOCKED','reason':action,'message':reason_message(action)}
            return {**result,'state':'RECONNECTING','reason':reason,
                    'message':reason_message(reason) if reason in MESSAGES else
                              'Le moteur attend un relevé MT5 récent pour rétablir les nouvelles copies.'}
        return {**result,'state':'BLOCKED','reason':reason,'message':reason_message(reason)}
    if reason is None:
        if control.get('desired')=='ACTIVE':
            if activation_expired:
                final_reason=(prep or {}).get('reason') or reason or 'ACTIVATION_TIMEOUT'
                return {**result,'state':'ERROR','reason':final_reason,
                        'message':'Activation non confirmée dans les 2 minutes. Cause : '+reason_message(final_reason)}
            return {**result,'state':'ACTIVATION_PENDING','reason':None,
                    'message':pending_message}
        paused=control.get('desired')=='PAUSED'
        if paused and control.get('confirmed')!='PAUSED':
            return {**result,'state':'PAUSE_PENDING','reason':None,'message':'OFF enregistré. Les nouvelles entrées s’arrêtent automatiquement.'}
        return {**result,'state':'PAUSED' if paused else 'READY_PENDING_AUTHORIZATION','reason':None,
                'message':'Nouvelles entrées en pause. Les positions déjà copiées restent suivies automatiquement.' if paused else 'Compte connecté. Appuyez sur ON pour démarrer la copie.',
                'can_activate':not paused,'can_resume':paused}
    if reason.startswith('OBJECTIVE_'):
        stage='BLOCKED_RISK'
    elif reason in {'ACCOUNT_DISCONNECTED','MEMBERSHIP_INACTIVE','REAL_ACCOUNT_REQUIRED','ACCOUNT_IDENTITY_CHANGED','CONFIGURATION_CHANGED'}:
        stage='BLOCKED'
    elif not p.get('master_assignment'):
        stage='UNASSIGNED';reason='MASTER_CHANGED'
    elif connected:stage='CONNECTED'
    elif prep and prep['reason'] not in ('','REAL_EXECUTOR_UNAVAILABLE'):
        stage='BLOCKED';reason=prep['reason']
    else:stage='VERIFIED' # Account ownership and persisted configuration, not execution.
    # A technical renewal never overrides the ON decision made by the client
    # or administration. It remains pending until native execution evidence is
    # current; it is not an administrative block.
    waiting=control.get('desired')=='ACTIVE' and reason in {'OPERATIONAL_RELEASE_REQUIRED','CONNECTION_EVIDENCE_REQUIRED','CONNECTION_EVIDENCE_STALE_OR_CHANGED','QUALIFICATION_CHANGED','EXECUTOR_MAINTENANCE'}
    if waiting:
        job_reason=(prep or {}).get('reason','')
        if activation_expired and prep and prep['state']=='PREPARING' and not job_reason:
            return {**result,'state':'ACTIVATION_PENDING','reason':reason,'message':pending_message}
        if activation_expired:
            final_reason=(prep or {}).get('reason') or reason or 'ACTIVATION_TIMEOUT'
            if copy_connected and final_reason=='CHECK_UNAVAILABLE' and reason in {
                'OPERATIONAL_RELEASE_REQUIRED','QUALIFICATION_CHANGED'
            }:
                final_reason=reason
            return {**result,'state':'ERROR','reason':final_reason,
                    'message':'Activation non confirmée dans les 2 minutes. Cause : '+reason_message(final_reason)}
        return {**result,'state':'ACTIVATION_PENDING','reason':reason,
                'message':reason_message(reason) if reason=='EXECUTOR_MAINTENANCE' else pending_message}
    # The existing admin display uses ERROR for an ON request that has stopped
    # progressing. Keep the persisted intent and its real blocking reason.
    if control.get('desired')=='ACTIVE' and stage!='BLOCKED_RISK':
        return {**result,'state':'ERROR','reason':reason,'message':reason_message(reason)}
    return {**result,'state':stage,'reason':reason,
            'can_activate':reason in {'OPERATIONAL_RELEASE_REQUIRED','CONNECTION_EVIDENCE_REQUIRED','CONNECTION_EVIDENCE_STALE_OR_CHANGED'},
            'message':reason_message(reason)}


def reason_message(reason):
    if reason in MESSAGES:
        return MESSAGES[reason]
    if reason in LABELS:
        return LABELS[reason]
    if isinstance(reason,str) and reason.startswith('UNSUPPORTED_OPTION_'):
        names={'FORCER_LOT_MINIMUM':'Forcer le lot minimum','INVERSER_TRADES':'Inverser les trades',
               'CONVERTIR_PENDING_INVALIDE':'Convertir les ordres en attente invalides',
               'DRAWDOWN_ACTIF':'Limite de drawdown','DRAWDOWN_GAIN_ACTIF':'Objectif de drawdown',
               'FILTRE_NEWS':'Filtre des actualités'}
        name=names.get(reason.removeprefix('UNSUPPORTED_OPTION_'),reason.removeprefix('UNSUPPORTED_OPTION_').lower().replace('_',' '))
        return 'Option non prise en charge : '+name+'. La connexion MT5 est indépendante de ce réglage.'
    return 'Démarrage impossible ('+str(reason)+').'
