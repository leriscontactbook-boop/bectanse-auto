'use strict';
(()=>{
const $=id=>document.getElementById(id), preview=document.body.dataset.preview==='true';
const el=(tag,txt,cls='')=>{const n=document.createElement(tag);n.className=cls;n.textContent=txt??'';return n};
const time=t=>t?new Date(t*1000).toLocaleString('fr-FR',{timeZone:'Europe/Paris',dateStyle:'short',timeStyle:'medium'}):'Indisponible';
const labels={MASTER_STALE:'Relevé du maître trop ancien',CPU_HIGH:'Processeur fortement sollicité',RAM_HIGH:'Mémoire sous tension',DISK_HIGH:'Espace disque limité',HEALTH_STALE:'Relevé Windows expiré',PROOF_STALE:'Collecte des preuves en retard',TERMINAL_AUTH_FAILED:'Accès MT5 refusés',OPERATIONAL_RELEASE_REQUIRED:'Autorisation de copie manquante',CONNECTION_EVIDENCE_REQUIRED:'Connexion à confirmer par MT5',OBJECTIVE_FINANCIAL_EVIDENCE_REQUIRED:'Historique financier incomplet',CONNECTION_EVIDENCE_STALE_OR_CHANGED:'Relevé du compte expiré',MANUAL_REVIEW:'Limite de tentatives atteinte'};
const advice={MASTER_STALE:'Contrôler le lecteur maître avant de conclure à une panne globale.',CPU_HIGH:'Vérifier les processus Windows et leur charge avant toute relance.',TERMINAL_AUTH_FAILED:'Faire vérifier le serveur et les accès par le membre. Aucun nouvel essai automatique.',OPERATIONAL_RELEASE_REQUIRED:'Contrôler la qualification des instruments et les preuves MT5.',OBJECTIVE_FINANCIAL_EVIDENCE_REQUIRED:'Attendre les transactions natives du courtier. Maintenir la protection.'};
function pair(box,title,value,cls='',note=''){
 const p=el('div','','pair'),left=el('div');left.append(el('b',title));
 if(note)left.append(el('span',note,'note'));
 p.append(left,value instanceof Node?value:el('span',value,'tag '+cls));box.append(p)
}
const panes=document.querySelectorAll('#vc .pane');
function open(id){panes.forEach(n=>n.hidden=n.id!==id);document.querySelectorAll('[data-pane]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.pane===id)))}
document.querySelectorAll('[data-pane],[data-open]').forEach(b=>b.onclick=()=>open(b.dataset.pane||b.dataset.open));open('summary');
let report,ref=0,inFlight=false,readAt=0;
const wait='Indisponible';
function render(d){
 const v=d.vps||{},now=Date.now()/1000,age=now-d.at,old=preview||!(age>=0&&age<=30),hostOld=preview||!(now-v.at>=0&&now-v.at<270);
 const rows=d.rows||[],fresh=r=>r.observed&&d.at>=r.observed&&d.at-r.observed<=30&&r.expires>d.at;
 const can=r=>fresh(r)&&r.entry&&r.until>d.at,live=r=>can(r)&&r.manage&&r.active;
 const values=[rows.filter(fresh).length,rows.filter(r=>r.confirmed).length,rows.filter(can).length,rows.filter(r=>r.until>d.at).length,rows.filter(live).length];
 $('stamp').textContent=(preview?'Aperçu local en lecture seule. ':old||hostOld?'Données partielles ou périmées. ':'')+'Relevé Académie du '+time(d.at)+' et VPS du '+time(v.at)+' (Paris).';
 $('heal').disabled=old||hostOld||!d.commands;
 for(const id of ['counts','slots','cost','metrics','resources','chain','highlights','accounts','issues','events','proofs','tasks','archive','commands'])$(id).replaceChildren();
 ['Connectés','Confirmés','Prêts à copier','Autorisations valides','Copies actives'].forEach((name,i)=>{const b=el('div',name,'metric');b.append(el('strong',old&&!preview?wait:values[i]));$('metrics').append(b)});
 const resources=$('resources');
 for(const [name,k] of [['Processeur','cpu'],['Mémoire RAM','ram'],['Disque système','disk']]){
  const box=el('div','','resource'),x=v[k];pair(box,name,x==null?wait:x+' %',x>=90?'warn':'');
  const rail=el('div','','rail'),fill=el('div','',x>=90?'high':'');fill.style.width=Math.min(100,Math.max(0,x||0))+'%';rail.append(fill);box.append(rail);resources.append(box)
 }
 pair(resources,'Durée de fonctionnement',v.uptime==null?wait:Math.floor(v.uptime/86400)+' j '+Math.floor(v.uptime/3600%24)+' h');
 pair(resources,'Processus MT5',v.mt5??wait,'','Tous processus, mises à jour comprises');
 const chain=$('chain');
 pair(chain,'VPS Windows',hostOld?'Relevé historique':'Signal reçu',hostOld?'':'ok');
 pair(chain,'Railway / '+(d.role||'web'),d.version||wait,'','Version du service interrogé');
 pair(chain,'PostgreSQL',d.db?'Lecture réussie':wait,d.db&&!old?'ok':'');
 pair(chain,'Compte maître',v.master_age==null?wait:'Relevé de '+v.master_age+' s',v.master_age>=15?'warn':'');
 pair(chain,'Workers en exécution',v.workers??wait,'',(v.versions||[]).join(' / '));
 const groups=new Map();
 function add(code,name){if(!groups.has(code))groups.set(code,[]);groups.get(code).push(name)}
 for(const code of v.alerts||[])add(code,'Windows');
 let proofCount=0;
 rows.forEach(r=>{
  const reason=r.reason||(!live(r)?'EXECUTION_UNCONFIRMED':'');
  if(reason)add(reason,r.name);
  const b=el('button','Détails');b.onclick=()=>{
    ref=r.ref;$('who').textContent=r.name;const node=$('diagnosis');node.replaceChildren();
    pair(node,'Serveur MT5',r.server||wait);pair(node,'Dernier relevé',time(r.observed));
    pair(node,'Confirmation administrative',r.confirmed?'Acquise':'Non confirmée');
    pair(node,'Ouverture',can(r)?'Autorisée':'Non validée');pair(node,'Gestion',fresh(r)&&r.manage?'Autorisée':'Non validée');
    pair(node,'Expiration',time(r.until));pair(node,'Diagnostic',labels[reason]||reason||'Cycle actif');
    pair(node,'Worker',r.worker||wait);pair(node,'Correspondances',r.mapping||wait);
    $('single').disabled=$('heal').disabled||!!r.active||r.reason==='TERMINAL_AUTH_FAILED';$('detail').showModal()
  };
  pair($('accounts'),r.name,b,'',[r.server,live(r)?'Copie active au relevé':labels[reason]||'Exécution non confirmée'].join(' / '));
  for(const p of r.proofs||[]){proofCount++;pair($('proofs'),r.name,'Maître '+p.master+' / transaction '+p.deal,'',p.at)}
 });
 if(!proofCount)$('proofs').textContent='Aucune nouvelle ouverture vérifiée sur cette période.';
 let idx=0;
 for(const [code,names] of groups){
  const name=labels[code]||(code==='EXECUTION_UNCONFIRMED'?'Exécution non confirmée':code);
  if(idx++<3)pair($('highlights'),name,names[0]==='Windows'?'Infrastructure':names.length+' compte(s)','warn');
  pair($('issues'),name,code,'warn',names.join(', ')+' — '+(advice[code]||'Consulter le relevé du composant avant de le relancer.'))
 }
 if(!idx)$('highlights').textContent='Aucun incident signalé dans le relevé.';
 for(const x of [...(v.actions||[]),...(d.events||[])])$('events').append(el('p',Array.isArray(x)?x.join(' / '):x));
 if(!$('events').childElementCount)$('events').textContent='Aucune intervention documentée dans ce relevé.';
 for(const x of [...(v.tasks||[]),...(v.services||[])]){
  const [key,state]=x.split(' ');pair($('tasks'),key,({'4':'En cours','3':'En attente',Running:'En cours'})[state]||state)
 }
 for(const x of d.backups||[])pair($('archive'),x.name,x.status,'',x.note);
 if(!d.backups?.length)$('archive').textContent='Aucun inventaire récent transmis. Ne pas en déduire une absence de sauvegardes.';
 const available=!hostOld&&!$('heal').disabled&&Array.isArray(v.slots)&&typeof v.parked==='number';
 const command=(label,key)=>{
  const btn=el('button',label);btn.type='button';btn.disabled=!available;
  btn.onclick=()=>{confirm(0,key);$('target').textContent=label};return btn
 };
 if((hostOld&&!preview)||typeof v.parked!=='number')$('counts').textContent='Mesure de capacité indisponible.';
 else{
  for(const [label,k] of [['Pilotes affectés','assigned'],['Pilotes en attente','idle'],['Réserve demandée','spares'],['Régulateur de capacité',null],['Places libres activables','capacity'],['Emplacements désactivés','disabled'],['Terminaux Auto','assigned_mt5'],['Terminaux sans pilote identifié','detached'],['Mises à jour MT5 Windows','updates'],['Mises à jour sans parent visible','orphans'],['Mémoire disponible en Mo','free_mb']])pair($('counts'),label,k?v[k]??wait:1);
  pair($('counts'),'Comptes éligibles au suivi',rows.length,'','Inclut les accès à vérifier. Les positions historiques sont traitées séparément.');
  for(const record of v.usage||[]){
   const [id,mb,cpu,slot]=record.split(' '),member=rows.find(r=>String(r.ref)===id);
   pair($('cost'),member?.name||'Référence '+id,mb+' Mo','', (slot==='NA'?'Sans pilote identifié':'Pilote '+slot)+' · CPU '+(cpu==='NA'?wait:cpu+' %'))
  }
  pair($('slots'),'Pilotes de réserve',command(v.spares===1?'Passer à deux pilotes':'Revenir à un pilote',v.spares===1?'RESERVE2':'RESERVE1'));
  for(const line of v.slots){
   const [id,status]=line.split(' '),tools=el('div','','tools');
   const btn=(label,key)=>tools.append(command(label+' le pilote '+id,key+id));
   if(['FREE','IDLE'].includes(status)){
    if(status==='IDLE')btn('Arrêter temporairement','PARK');
    btn('Désactiver','DISABLE');if(status==='FREE')btn('Archiver','ARCHIVE')
   }else btn('Réautoriser','ENABLE');
   pair($('slots'),'Emplacement '+id,tools,'',({FREE:'Libre',IDLE:'En attente',DISABLED:'Désactivé',PARKED:'Suspendu pour dix minutes',ARCHIVED:'Archivé'})[status])
  }
  pair($('slots'),'Entretien',command('Nettoyer les archives de pilotes de plus de 30 jours','CLEAN'));
 }
 const restart=el('button','Redémarrage sécurisé');restart.type='button';restart.disabled=$('heal').disabled;restart.onclick=()=>confirm(0,'RESTART');
 pair($('commands'),'Services Windows',restart,'','Relance uniquement les tâches autorisées et arrêtées. Aucun arrêt forcé.');
 report={releve:time(d.at),vps:time(v.at),version:d.version,mesures:v,comptes:values,incidents:[...groups].map(([code,list])=>({code,nombre:list.length,action:advice[code]})),journal:d.events};
}
async function refresh(){
 if(inFlight)return;inFlight=true;$('refresh').disabled=true;
 try{const res=await fetch('/admin/api/vps',{cache:'no-store',signal:AbortSignal.timeout(12000)});if(!res.ok)throw Error();const d=await res.json();if($('detail').open)$('detail').close();render(d);readAt=Date.now()}
 catch{render({});$('stamp').textContent='Lecture impossible. Les états et commandes sont suspendus.'}
 finally{inFlight=false;$('refresh').disabled=preview}
}
$('close').onclick=()=>$('detail').close();
$('export').onclick=()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:'application/json'}));a.download='bectanse-incident.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)};
let mode='RECOVER';
function confirm(refId,action='RECOVER'){mode=action;ref=refId;$('target').textContent=refId?$('who').textContent:mode==='RESTART'?'Relancer uniquement les services arrêtés et vérifiés':'Services arrêtés et préparations éligibles en défaut';$('confirm').showModal()}
$('single').onclick=()=>{$('detail').close();confirm(ref)};$('heal').onclick=()=>confirm(0);$('cancel').onclick=()=>$('confirm').close();
$('submit').onclick=async()=>{
 if($('heal').disabled||Date.now()-readAt>30000)return;
 $('submit').disabled=true;
 try{const res=await fetch('/admin/api/vps/recover',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':document.querySelector('meta[name=csrf-token]').content},body:JSON.stringify({ref,mode,confirm:true,nonce:crypto.randomUUID().replaceAll('-','')})});if(!res.ok)throw Error();const data=await res.json();$('feedback').textContent=(data.maintenance?'Demande transmise au VPS. Consulter le journal au prochain cycle. ':'')+data.queued+' préparation(s) en file.'}
 catch{$('feedback').textContent='Résultat non confirmé. Consulter les journaux avant toute nouvelle commande.'}
 finally{$('confirm').close();$('submit').disabled=false;refresh()}
};
$('refresh').onclick=refresh;refresh();
if(!preview)setInterval(()=>{if(Date.now()-readAt>30000){$('heal').disabled=true;$('single').disabled=true}if(!$('confirm').open&&!$('detail').open)refresh()},15000);
})();
