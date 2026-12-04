# FX affiliation — première phase, observation

Cette version conserve les validations manuelles et ajoute `/admin/essais-broker/affiliation`.
Par défaut, le mode est `off`. Aucun appel FX, message, accès membre ou ordre de trading n'est déclenché par l'intégration.
Le mode `observe` autorise une lecture explicite via « Vérifier maintenant ». Avec `FX_AFFILIATION_POLLING=1`, le service web effectue aussi une lecture toutes les deux minutes. Il ne modifie pas les dossiers métier. Le worker attend deux minutes au démarrage et reste indépendant du runtime de trading.
Le fonctionnement entièrement automatique et les relances ne sont pas encore activables dans cette version.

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
- Tables additives séparées. Aucune suppression, aucune modification du moteur de copy trading, aucun message externe.
- Les dossiers conservés en manuel et les validations existantes fonctionnent indépendamment de FX.

## Validation

`BROKER_TRIAL_TEST_DB=bct_deposit_audit python -m pytest tests/test_broker_affiliation.py tests/test_broker_trial_deposits.py -q`

Les scripts `tests/check_broker_affiliation_browser.py` et `tests/check_broker_trial_browser.py` utilisent cette base locale dédiée, avec schémas jetables et transports neutralisés. Ils vérifient les contrôles réels et les largeurs 1440, 390 et 320 pixels.

La suite de pré-déploiement conserve ses tests existants. Elle applique désormais les migrations des essais dans son schéma isolé avant de tester le code de la version candidate.

## Activation ultérieure

Après autorisation de l'accès FX : vérifier `/me`, confirmer le format réel, comparer des dossiers connus en observation, puis ajouter les transitions automatiques sous contrôle de versions/verrous et avec les mêmes protections d'éligibilité. Le contrôle KYC reste à la charge du broker et ne doit pas être inventé à partir de la qualification de commission.
La validation d'un dépôt ne pourra être automatisée que si l'API apporte une preuve exploitable en EUR ; sinon conserver le bouton manuel pour cette étape.
Les messages WhatsApp nécessitent une connexion officielle d'envoi ; un lien `wa.me` n'est pas une API.

## Retour arrière

Remettre le mode sur `off` pour arrêter les observations. Les tables ajoutées peuvent rester en place sans effet sur l'ancienne version.
Le dernier déploiement web réussi avant ce travail est `5b9d257c-42db-4442-bbf0-ed232cac157b` (commit `b8e4e32924`).
Ne pas redéployer le service runtime ou modifier le serveur MT5 pour cette phase.
