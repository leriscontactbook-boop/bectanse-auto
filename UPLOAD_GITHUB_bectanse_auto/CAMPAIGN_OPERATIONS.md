# Parcours des 15 jours — exploitation

La campagne utilise `/accesgratuit`. `/decouverte/commencer` fonctionne aussi sans visite préalable. Le compte BCT ouvre Explorer après confirmation d’e-mail. L’équipe vérifie ensuite le rattachement, puis un dépôt unique d’au moins 350 EUR. Les 15 jours commencent seulement lors de l’activation admin. L’activation ne déclenche pas le trading.

## Envois techniques

`campaign_mail_outbox` conserve les confirmations et codes BCT chiffrés. Les requêtes d’inscription n’attendent aucun prestataire. Le scheduler `campaign_technical_mail` reprend les envois, avec bail en base, temporisation et reprise des tâches abandonnées. Une limitation temporaire du fournisseur ne consomme pas les tentatives de panne. Les confirmations expirées/consommées ne sont plus envoyées. Les notifications de dossier conservent leur file `broker_trial_outbox` et leurs contrôles contre les messages devenus obsolètes.

L’écran `/admin/essais-broker` affiche les files techniques, les échecs et les reprises manuelles. Un message marqué envoyé signifie accepté par le fournisseur, pas nécessairement reçu. Examiner toute attente supérieure à dix minutes. Garder un fournisseur avec quota suffisant et surveiller les erreurs 429 ; le test iCloud seul ne certifie pas les autres messageries.

## Identité et anciens dossiers

Nom, prénom et téléphone international sont obligatoires pour les nouvelles inscriptions. Un ancien compte Explorer incomplet passe par `/explorer/completer-profil`. Les coordonnées broker sont préremplies depuis BCT et conservées distinctement pour la vérification ; une différence de téléphone est signalée à l’admin. WhatsApp reprend le téléphone BCT si aucun numéro broker n’a encore été saisi.

Une protection en base refuse les nouveaux doublons d’e-mail. Les doublons historiques ne sont ni supprimés ni fusionnés automatiquement : une confirmation ambiguë est refusée avec une orientation vers le support, tandis que les codes BCT existants restent utilisables. Examiner ces dossiers avant de choisir le compte à conserver. Ne pas supprimer des historiques, paiements ou rattachements par simple ressemblance.

## Traitement admin

La recherche et les filtres sont appliqués en base ; dossiers et candidats disposent de pages de 50 résultats. Les demandes en attente de contrôle passent en premier, les plus anciennes d’abord. Affecter un responsable et vérifier la file chaque jour pendant la campagne. Confirmer les données dans le dashboard broker ; les déclarations du client ne suffisent pas.

## Livraison et vérification

Le dépôt contient la photographie du code et des médias déjà déployés, puis les corrections de campagne. `campaign_release.py` applique les migrations additives et synchronise les scripts/styles de présentation versionnés vers le volume média sans supprimer les médias. Les scripts de modification de source sur volume ne font plus partie de la commande de démarrage. Railway et Docker exécutent la même commande.

Après livraison : `/health` doit répondre 200 avec scheduler actif ; contrôler `/accesgratuit`, le formulaire mobile, le téléphone et les tests isolés. Surveiller les files et la latence avant d’augmenter le budget publicitaire. Aucun volume de trafic cible n’a été communiqué ; ne pas assimiler la validation fonctionnelle à une capacité illimitée.

Les trois suites isolées sont exécutées automatiquement avant chaque livraison Railway. Un échec bloque la mise en ligne. Les tests de charge limités restent manuels.

## Continuité des mises à jour et liens de reprise

Le service public utilise `BECTANSE_SERVICE_ROLE=web` et ne monte plus de volume. `deployment_start.py` lance uniquement HTTP ; les migrations et les contrôles sont effectués avant la bascule. Railway attend `/health`, conserve l’ancienne version 30 secondes et accorde 180 secondes aux requêtes en cours. Les sessions et signatures conservent leur clé existante.

`bectanse-runtime`, sur le réseau privé, conserve le volume, les médias et les tâches planifiées. Son code est épinglé sur une version validée : les mises à jour ordinaires du site ne le redémarrent pas. Ne pas lui ajouter `BECTANSE_MEDIA_ORIGIN` (cela créerait une boucle). Le service public lui transmet uniquement les requêtes de médias après les contrôles d’accès. Les requêtes Range des vidéos sont conservées. Une maintenance du runtime doit être préparée séparément ; cette séparation ne prétend pas rendre une panne de base de données ou d’hébergeur impossible.

Le calendrier technique auparavant conservé dans un petit fichier utilise `runtime_snapshots` partagé en base (`BECTANSE_SHARED_SNAPSHOTS=1`), avec la même validation et durée de fraîcheur. Le volume original reste conservé, aucun média n’est supprimé.

Un membre connecté retrouve son propre dossier sans dépendre d’un ancien cookie d’invitation. Les liens copiés se terminant par `/connexion` reviennent à l’invitation en GET ; la déconnexion/changement de compte reste une action POST protégée. La page `/offre-decouverte` retrouve la destination après connexion. Le fragment de fiche admin est résolu côté serveur, indépendamment du filtre et de la pagination. Les contrôles d’accès, liens invalides, comptes distincts et validations obligatoires restent effectifs.
