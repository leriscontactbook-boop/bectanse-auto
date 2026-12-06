# FX affiliation — rattachement et relances assistés

L’API FX reste en lecture seule. La page `/admin/essais-broker/affiliation` permet d’activer séparément l’automatisation métier, désactivée par défaut à la migration.

Avec le mode API actif et l’option automatique cochée, une correspondance exacte et unique fait passer un dossier éligible `invited` ou `referral_pending` à `deposit_ready`, avec acteur `system:fx-affiliation`, référence FX et historique. Les corrections humaines, dossiers suspendus, abonnements et accès existants sont exclus. Le broker reste responsable du KYC.

Une confirmation par email est préparée une seule fois. Deux relances maximum sont prévues à 24 h et 72 h, uniquement si premier dépôt et nombre de dépôts valent explicitement zéro, sans déclaration du membre. Toute somme positive, devise inconnue, ambiguïté, correction ou déclaration arrête les relances. Le délai des dossiers préexistants commence à l’activation de l’automatisation, sans rattrapage massif. Le seuil de 350 EUR, la transaction et l’ouverture des 15 jours restent manuels.

Les emails utilisent Brevo avec une file indépendante du runtime historique. Le résultat est contrôlé juste avant l’envoi : pause, éligibilité, état et observation de moins de cinq minutes. Un marqueur durable prévient la répétition d’un envoi dont le résultat est incertain après crash. Les échecs incertains restent à vérifier, sans bascule vers un second transport. Le prestataire confirme la prise en charge, pas la réception dans la boîte du client.

Le bouton « Garder en manuel » suspend les décisions et emails du dossier. Décocher l’automatisation conserve l’observation ; le mode manuel arrête aussi l’API. Les validations manuelles restent dans la fiche d’essai. Aucun ordre de trading ni droit d’accès n’est modifié par FX.

## Préparation et accès

Service web Railway : `4d00c58d-1042-4825-bba5-b76a49933813`, région us-west2.
Les IP de sortie fixes ont été activées le 4 décembre 2026 ; Railway indique qu'un redéploiement est nécessaire pour les utiliser :

- 152.55.176.240
- 162.220.232.252
- 152.55.177.193

Les trois IP doivent être autorisées dans FX. Elles sont partagées ; la clé reste indispensable. Ne pas autoriser une plage réseau entière.
La clé est uniquement enregistrée dans `FX_AFFILIATION_KEY`, secret du serveur web. Ne jamais la placer dans Git, le HTML, une URL ou un journal.
`FX_AFFILIATION_BROKER` doit être la clé exacte retournée par `/api/v1/me`.

## Contrat fournisseur vérifié le 4 décembre 2026

Les appels authentifiés depuis Railway ont validé `/me` et les deux pages de `/registrations`. La clé de filtre est `BULLWAVES`, mais les lignes retournent le libellé `BullWaves` : cette différence est explicitement prise en compte.

Configuration utilisée, sans secret :

```json
{"rows":"rows","total":"total","trader_id":"trader","name":"customerName","broker":"broker","broker_value":"BullWaves","first_deposit":"firstDeposit","deposit_count":"depositCount"}
```

L'API a retourné 114 inscriptions BullWaves, dont 18 avec un premier dépôt positif. Aucune des 114 lignes ne contenait de devise ni de référence de transaction. La simulation sans écriture sur les dossiers BCT en cours a trouvé 33 inscriptions sans dépôt, 1 inscription avec dépôt à contrôler, 16 cas ambigus et 142 noms non retrouvés. Ces chiffres sont une photographie du contrôle, pas des totaux permanents.

Le nom du dossier broker est prioritaire. S'il n'est pas encore renseigné, le nom BCT est utilisé, sans modifier les données du client ni exiger une nouvelle saisie.

Les champs d'argent doivent exprimer un montant en unité monétaire, pas en centimes. Une devise absente ou USD entraîne une vérification manuelle ; aucune conversion implicite.
Une référence de transaction absente entraîne également une vérification manuelle. Ni commission, ni qualification commerciale, ni dépôt net ne sont utilisés comme preuve d'un dépôt unique de 350 EUR.
Les fixtures des tests sont synthétiques : elles ne prétendent pas reproduire le contrat réel FX.

## Garanties et limites

- GET uniquement vers l'origine FX fixe ; redirections interdites et clé jamais consignée.
- Pagination complète, 100 lignes/page, 20 pages maximum, durée bornée ; un lot incomplet n'est jamais appliqué.
- Verrou PostgreSQL partagé entre instances, intervalle minimum de deux minutes ; pas de boucle de relance sur 401/403/429.
- Correspondance exacte du nom après normalisation casse/espaces/Unicode NFC ; pas de rapprochement approximatif. Homonymes : contrôle manuel. Le Trader ID FX est conservé séparément de la référence manuelle, qui peut désigner le compte MT5.
- Les pauses et les erreurs sont visibles. Le dernier résultat réussi reste daté ; un échec ne vaut pas absence d'inscription.
- Tables additives séparées. Aucune suppression ni modification du moteur de copy trading. Les emails sont uniquement envoyés lorsque l’automatisation est activée.
- Les dossiers conservés en manuel et les validations existantes fonctionnent indépendamment de FX.

## Validation

`BROKER_TRIAL_TEST_DB=bct_deposit_audit python -m pytest tests/test_broker_affiliation.py tests/test_broker_trial_deposits.py -q`

Les scripts `tests/check_broker_affiliation_browser.py` et `tests/check_broker_trial_browser.py` utilisent cette base locale dédiée, avec schémas jetables et transports neutralisés. Ils vérifient les contrôles réels et les largeurs 1440, 390 et 320 pixels.

La suite de pré-déploiement conserve ses tests existants. Elle applique désormais les migrations des essais dans son schéma isolé avant de tester le code de la version candidate.

## Limites

La validation des 350 EUR reste manuelle. Les messages WhatsApp nécessitent une connexion officielle d’envoi ; le lien de contact est `https://wa.me/15056497950`. Aucune automatisation WhatsApp n’est incluse.

## Retour arrière

Remettre le mode sur `off` pour arrêter les observations. Les tables ajoutées peuvent rester en place sans effet sur l'ancienne version.
Le déploiement d’observation précédent est `891bfc55-1dfe-462c-a764-2270fccbc186` (commit `2d09e54`).
Ne pas redéployer le service runtime ou modifier le serveur MT5 pour cette phase.

## Contacts WhatsApp de l’équipe

Les fiches des essais privés et de l’assistance FX proposent un brouillon adapté à l’étape, modifiable avant ouverture de WhatsApp. Le numéro international est vérifié et peut être corrigé pour ce contact sans modifier la fiche membre. Aucun message WhatsApp n’est envoyé par le serveur.

La préparation réserve le dossier pendant 15 minutes. Un autre équipier ne peut pas préparer un second contact simultané. Un WhatsApp confirmé ou un email envoyé depuis moins de 24 heures exige une confirmation explicite avant une nouvelle préparation. L’étape est revérifiée avant l’ouverture de WhatsApp ; une évolution vers dépôt détecté/déclaré impose de refaire le brouillon.

L’équipe confirme manuellement l’envoi après l’avoir effectué dans WhatsApp. L’ouverture seule ne vaut jamais preuve d’envoi. L’historique conserve le texte préparé, le numéro, l’acteur et les dates ; il ne prétend pas connaître les éventuelles modifications faites dans WhatsApp ni la réception du message. Les préparations abandonnées expirent ; leur propriétaire peut les annuler ou déclarer tardivement un envoi réellement effectué.

Les emails automatiques de relance de dépôt sont différés pendant une préparation WhatsApp active et pendant les 24 heures suivant un envoi déclaré. Les confirmations de rattachement restent distinctes. Les accès membres et la validation manuelle des 350 EUR ne changent pas.

## Telegram FX : inscriptions et dépôts

Le worker observe toutes les inscriptions du broker configuré (Bullwaves), y compris sans dossier BCT. La première lecture complète établit une référence silencieuse ; elle ne rejoue pas l'historique. Une nouvelle ligne déclenche une alerte d'inscription, un premier dépôt positif ou une augmentation du compteur déclenche une alerte dépôt. Le premier montant retourné est identifié comme premier dépôt du compte, jamais comme montant du dernier versement ; une devise absente reste absente. La validation des 350 EUR reste manuelle.

Les événements sont dédupliqués par Trader ID, type et compteur de dépôt. Le compteur mémorisé ne diminue pas. Une réservation SQL est validée avant l'appel Telegram (sans parse_mode ni retry réseau). Un timeout ou un crash après réservation n'est pas rejoué automatiquement : l'état incertain/sending reste visible dans Assistance FX pour contrôle humain. Cette stratégie évite les doublons mais ne promet pas une livraison exactement une fois en cas de panne réseau. Les erreurs Telegram explicites sont conservées sans renvoi aveugle. Le canal équipe est celui déjà configuré pour les essais privés.

La vue Essais privés inclut les observations API, date de lecture et devise disponible, et place les dépôts détectés non encore validés dans À traiter. Les notifications habituelles des essais comportent désormais le nom et le code BCT.

## Telegram FX : commissions enregistrées (6 décembre 2026)

La documentation authentifiée `/acces-api` confirme la route en lecture seule
`GET /api/v1/commissions`. Sa réponse a été vérifiée depuis Railway : `rows`,
`total`, et pour chaque ligne `id`, `broker`, `trader`, `type`, `date`, `month`,
`amount`, `isNew`. Il n’existe pas de champ de validation ni de devise dans cette
réponse. Le relevé Commissions affiche la part de l’affilié ; le versement est
suivi séparément dans Mes paiements. Ni `qualified`, ni `status=active`, ni un
dépôt, ni `isNew` ne servent à déduire une commission validée.

L’alerte s’intitule donc « Nouvelle commission enregistrée » : une ligne positive
présente dans ce relevé, sans prétendre que son paiement est effectué. Le montant
est repris sans conversion et signale que l’API ne fournit pas la devise.

Le worker lit toutes les pages, avec le broker configuré, toutes les deux minutes.
Une première photographie complète crée une référence silencieuse indépendante
des alertes d’inscriptions/dépôts. Les anciens identifiants positifs sont mémorisés
sans notification. Une ligne ancienne ajoutée tardivement est également ignorée
si sa date précède cette référence. Une ligne auparavant nulle devenant positive
peut déclencher une alerte. Les valeurs nulles, négatives, les photos incomplètes
et les réponses malformées ne déclenchent pas de commission positive.

La clé unique est le broker et l’identifiant de commission, jamais le trader seul
(un trader peut avoir plusieurs commissions). Les variations du montant, les
relectures, suppressions temporaires et redémarrages ne renvoient pas la même
commission. Le transport Telegram existant réserve durablement chaque événement
avant envoi ; un résultat incertain n’est pas rejoué automatiquement. Les erreurs
de lecture et délais de reprise sont stockés dans `broker_fx_commission_state`.
Les tests utilisent une base locale isolée et un transport Telegram simulé.
