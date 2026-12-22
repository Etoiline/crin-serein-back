# Crin Serein Back

API FastAPI de Crin Serein, partagée par l'application web et l'application mobile.

Version de l'API : `0.5.1`, déclarée dans `pyproject.toml` et synchronisée avec
`crin_serein.__version__`, utilisé par la documentation OpenAPI.

[Historique des changements](CHANGELOG.md) · [Instructions agent et validation](AGENTS.md)

## Démonstration Railway

La branche `demo`, créée depuis `dev`, sert de source au déploiement de démonstration.
`dev` conserve le développement commun et `main` est destinée aux versions validées
de l'application réelle. La sélection de branche dans Railway est décrite dans le guide.

La démo utilise trois services Railway nommés `Postgres`, `Api` et `Web`.
Seul `Web` reçoit un domaine public. Il relaie `/api` vers l'API privée, qui
joint une base dédiée avec TLS vérifié et un rôle distinct pour les migrations.
Le [guide Railway et OVHcloud](../crin-serein-doc/guides/deployer-demo-railway-ovh.md)
détaille le déploiement et la configuration DNS.

Pour une **nouvelle instance**, exécuter cette commande PowerShell à la racine
du backend, avec l'environnement Python de développement activé. Remplacer les
deux noms d'exemple par le domaine privé de `Postgres` et le domaine public de
`Web`, fourni par Railway ou personnalisé.

```powershell
python -m scripts.prepare_railway `
  --database-host postgres.railway.internal `
  --public-web-url https://demo.example.org `
  --support-email (Read-Host "Adresse de support de la démo")
```

`--public-web-url` est obligatoire. Cette origine HTTPS devient `PUBLIC_WEB_URL`
et la première entrée de `ALLOWED_WEB_ORIGINS`. Pour chaque autre domaine servant
la même application, ajouter `--allowed-web-origin https://www.example.org` à
la commande. Chaque origine doit être explicite, sans chemin ni joker. Pour un
domaine internationalisé, utiliser sa forme ASCII (Punycode). Le script retire
les doublons et conserve les ports HTTPS autres que 443.

Importer les trois fichiers `.env` de `.secrets/railway-demo` dans les services
correspondants. Garder ce dossier privé. Pour une autre instance, choisir un
dossier neuf avec `--directory`. Pour changer le domaine d'une démo existante,
adapter le routage de `Web` et les deux variables d'origine du service `Api` en conservant
les secrets et certificats existants.

L'image utilise sa dernière étape `production` ; Compose conserve ses cibles locales.
`DEMO_MODE=true` exige `EMAIL_MODE=disabled` et `ACCOUNT_JOBS_ENABLED=false`.
Au démarrage, le seul compte fictif est préparé avec trois chevaux, 40 soins et
des rappels. Son carnet est restauré chaque jour à Paris ; les parcours personnels
et administratifs sont refusés côté API. Une base contenant d'autres comptes ou
textes d'utilisation est refusée. La préparation ne modifie pas les services distants.

Le carnet partagé est plafonné par défaut à 15 chevaux, 200 soins, 100 rappels
enregistrés et 20 Mio de photos réencodées. Les ajouts, modifications et suppressions
partagent une limite de 30 écritures par minute et par adresse IP. Les réglages
`DEMO_MAX_*`, `DEMO_WRITE_LIMIT` et `DEMO_WRITE_WINDOW_SECONDS` sont décrits dans
le guide Railway et restent inactifs hors démo. Les contrôles de capacité sont
sérialisés avec la restauration quotidienne ; les refus ne conservent aucune
modification métier et les lectures restent accessibles.

## Administration des comptes

Pour une base neuve, suivre [la première installation](#première-installation-hors-démo).
La création du premier administrateur est réservée à l'exploitant dans le terminal.
Une inscription web crée toujours un compte ordinaire.

La première [administration des comptes](../crin-serein-doc/administration.md)
est validée le 16 octobre 2026 avec les rôles `admin` et `user`, `user` par défaut, et la liste
paginée `GET /admin/users` réservée aux administrateurs. `0011_user_roles` ajoute
la colonne et sa contrainte ; `scripts/set_user_role.py` attribue explicitement
un rôle à un compte existant, sans route publique d'élévation. La liste combine
un filtre de rôle et une recherche par pseudo ou email avant la pagination.

L'extension suivante permet de modifier rôle et état par `PUT /admin/users/{id}`,
avec CSRF, contrôle des droits sous verrou et protection du dernier admin actif
et vérifié. Désactiver un compte révoque ses anciens accès dans la même transaction.
Cette extension est validée par l'utilisateur le 16 octobre 2026.

## CGU versionnées

La [gestion des CGU](../crin-serein-doc/cgu.md) ajoute les versions et brouillons
administratifs, l'accord atomique à la confirmation du compte et les nouvelles
acceptations après un changement important. Une fois les migrations appliquées,
l'administrateur publie explicitement le texte initial. Aucun texte ni accord
n'est créé automatiquement lors de l'installation.

La mise en œuvre est validée le 17 octobre 2026. Les documents juridiques restent
des brouillons ; les contrôles d'ouverture des inscriptions et la suite sont
suivis dans les [travaux à terminer](../crin-serein-doc/a-faire.md).

## Responsabilités prévues

- Inscription, connexion et gestion de la session utilisateur.
- Gestion des chevaux appartenant à l'utilisateur connecté.
- Historique des soins : dentiste, maréchal-ferrant, vermifuge, vétérinaire, cure et autres soins.
- Enregistrement et consultation des dates des prochains soins.
- Contrôle d'accès aux chevaux et aux soins de leur propriétaire.

## Socle disponible

- Application FastAPI dans `src/crin_serein`, avec configuration Pydantic.
- Connexion PostgreSQL avec SQLAlchemy et Psycopg.
- Migrations Alembic appliquées par un service et un compte dédiés avant le serveur.
- Connexions PostgreSQL TLS vérifiées, compte API limité et secrets séparés par service.
- Contrôles HTTP de santé du processus et de disponibilité de la base.
- Dépendances verrouillées par Poetry et vérifications Pytest, Ruff et Mypy.

Le premier [carnet chevaux](../crin-serein-doc/chevaux.md) est validé le 11 octobre 2026 :
liste, ajout, consultation, modification et suppression par le seul responsable authentifié.
`DELETE /horses/{horse_id}` vérifie la session, l'origine, le CSRF et la révision
confirmée. Il renvoie `204` sans corps après le commit.
`0005_horses` ajoute sa table sans modifier les comptes et sessions. Le [guide de test](../crin-serein-doc/guides/tester-chevaux.md)
décrit les essais sur PostgreSQL et le navigateur réels.

La photo facultative demandée ensuite utilise la migration additive
`0015_horse_photos` et Pillow pour valider JPEG, PNG et WebP (5 Mo et 20 millions
de pixels maximum), appliquer l'orientation et réencoder sans métadonnées.
Les POST/PUT de fiche acceptent `photo` en URL de données base64 ; l'omission
préserve la photo existante et `null` la retire. Les pixels et la fiche sont
enregistrés atomiquement. `photo_url` indique la lecture privée
`GET /horses/{id}/photo?v={version}`. Après le contrôle de session et des CGU,
un seul `SELECT` lit le WebP en filtrant par cheval et par responsable. La réponse
conserve `Cache-Control: no-store`. Les compteurs, les listes, les fiches JSON et
les options ne sélectionnent pas `photo_data`.
L'export inclut `photos/{id}.webp`. Supprimer une fiche retire aussi sa photo.
Reconstruire l'image API pour installer la dépendance avant de relancer le service.

Les fiches retournent une `revision` UUID, initialisée par la migration
`0017_horse_revision` pour les fiches existantes. `PUT /horses/{id}` attend la
révision lue lors de la préparation du brouillon. Une seule instruction SQL
vérifie l'identifiant, le responsable et la révision, puis écrit les champs et
la photo avec une nouvelle révision. Une révision dépassée reçoit
`409 horse_revision_conflict` et le client doit relire la fiche.
Appliquer la migration et coordonner la mise à jour de l'API avec celle du web.

Pour supprimer un cheval, un soin, un rappel individuel ou une règle générale,
envoyer un `DELETE` sans corps avec `X-Revision` contenant l'UUID `revision` de la
version présentée à l'utilisateur. Conserver le cookie, le jeton CSRF et
`Content-Type: application/json`. Un en-tête absent ou invalide entraîne
`422 validation_error` sur `revision`, y compris pour un ancien client.

La base vérifie l'identifiant, le responsable et la révision dans le même
`DELETE`. Pour un soin ou un rappel individuel, elle vérifie aussi le rattachement
au cheval demandé. Si aucune ligne n'est supprimée, une lecture
privée distingue une version dépassée (`409`, même code que pour le `PUT`)
d'une ressource absente ou inaccessible (`404`). Deux suppressions simultanées
d'une même version donnent un seul `204`.

L'ajout d'un soin ou d'un rappel individuel renouvelle la révision du cheval dans
la transaction de création. Le premier `UPDATE` vérifie le responsable et verrouille
la fiche jusqu'au commit. Deux résultats sont possibles en cas de suppression.

- Si le cheval a été supprimé, le `POST` reçoit `404 horse_not_found` avant l'insertion.
- Si l'ajout réussit, le `DELETE` portant l'ancienne révision reçoit
  `409 horse_revision_conflict`. Le nouveau soin ou rappel reste disponible.

La révision protège également le `PUT` de la fiche. Une ancienne saisie doit donc
être relue après un ajout, même si les champs de la fiche et `updated_at` sont
inchangés. Une correction ou un retrait d'un élément existant conserve la révision
du cheval. Une validation refusée, un doublon ou une panne annule aussi le changement
de révision. `INSERT … RETURNING` fournit les valeurs utiles à la réponse avant
la libération du verrou. Le serveur ne confirme la création qu'après le commit.

Ces contrôles réutilisent les colonnes existantes des migrations `0017` et
`0018`. Les [tests de concurrence](tests/test_deletions_postgres.py) reproduisent
sur PostgreSQL une modification pendant la suppression, deux suppressions simultanées
et les deux ordres d'exécution entre un ajout et la suppression du cheval.

La pagination des chevaux, demandée le 25 octobre 2026, est validée le 26 octobre 2026.
`GET /horses` renvoie `{ items, total, all_total, offset, limit }`, avec 25 fiches
par défaut et 100 au maximum. La recherche `q` dans nom, race et notes et le
filtre `sex` précèdent les compteurs et la limite SQL. Les accents et ligatures
sont normalisés comme dans les soins ; `unknown` sélectionne les sexes absents.
`GET /horses/options` lit seulement les identifiants et noms de tout le carnet
pour les sélecteurs, sans charger les notes ni les dates. Toutes ces lectures
restent limitées au compte connecté ; aucune migration n'est nécessaire.

Les [champs et règles des soins](../crin-serein-doc/soins.md) sont confirmés le
11 octobre 2026. L'étape 4 prépare les modèles `CareType` et `CareEvent` ainsi que
`0006_care_events` : huit types prédéfinis, historique vide, contraintes et index.
La suppression d'un cheval retire ses soins par cascade SQL ; le compte et le
catalogue sont conservés. Le [guide de vérification](../crin-serein-doc/guides/tester-soins.md)
décrit les essais des modèles et de la migration sur PostgreSQL isolé.
L'étape 5 implémente `GET /care-types` et les opérations GET, POST, PUT et DELETE
sous `/horses/{horse_id}/care-events`. L'historique est trié par date avec un filtre
facultatif `care_type_id`. POST et PUT valident les sept champs retenus, réservent
la fin au type Cure et refusent une date future de soin. PUT efface les champs
facultatifs omis ; le commit précède les confirmations. Les lectures et écritures
contrôlent le responsable en SQL, avec sessions, origine et CSRF réutilisés.
Le catalogue et les soins portent `Cache-Control: no-store`, erreurs comprises.
Le soin retourné contient un UUID `revision`. `PUT` exige la révision lue lors
de l’ouverture du formulaire et la renouvelle dans la même instruction SQL que
les champs du soin. Pour `DELETE`, envoyer cette révision dans `X-Revision`.
Une révision dépassée reçoit `409 care_revision_conflict`.
La lecture privée `GET /care-events` regroupe les soins de tous les chevaux du
responsable connecté. Ses paramètres facultatifs `horse_id` et `care_type_id`
se combinent ; la jointure SQL exclut les autres comptes avant chargement.
Les deux historiques retournent `{ items, total, offset, limit }`, avec 25 soins
par défaut et 100 au maximum. Les filtres et la recherche précèdent le comptage
et la pagination SQL. `GET /care-events/expenses?year=2026` calcule séparément
les douze sommes mensuelles de toute la sélection, les nombres de soins et de
prix renseignés, ainsi que les années disponibles du compte. Les montants sont
transmis comme chaînes décimales exactes ; aucune migration n'est ajoutée.
Elle réutilise les tables et les contrats existants.

Les liens des dépenses vers l'historique utilisent `year` (1 à 9999) et
`month` facultatif (1 à 12, avec une année obligatoire). Ces bornes sur la date
du soin précèdent le comptage et la pagination, pour l'année complète comme
pour un seul mois ; la date de début reste la référence d'une cure.
Les deux lectures d'historique acceptent aussi `q`, limité à 200 caractères.
Chaque mot doit figurer dans les notes, le produit ou le professionnel, sans
distinction de casse ou d'accents, avec les filtres de cheval et de type conservés.
Les caractères de LIKE sont traités littéralement. Les fonctions natives de
PostgreSQL effectuent le filtre avant chargement, sans migration supplémentaire.
Swagger publie les contrats, et le guide décrit les essais HTTP et PostgreSQL.
Le 12 octobre 2026, l'utilisateur confirme le prix facultatif en euros, au centime
près et acceptant 0 €. `0007_care_price` ajoute `NUMERIC(10, 2)` sans réécrire
les anciens soins. L'API refuse les prix négatifs ou trop précis et renvoie
une chaîne à deux décimales ou `null`, pour conserver les centimes exacts.
Le [parcours web des soins](../crin-serein-doc/soins.md#parcours-web-implémenté)
propose désormais l'ajout, l'historique filtrable, la modification et la suppression.
La configuration des rappels est validée et décrite ci-dessous.

## Authentification validée

Les comptes utilisent l'email, un mot de passe et un nom d'affichage facultatif.
La connexion attend la vérification de l'email. L'API expose les parcours `/auth` :
inscription, confirmation, connexion, utilisateur courant, déconnexion et récupération.
Les sessions sont révocables en base, avec cookies protégés et contrôle CSRF.
Les mots de passe sont hachés avec Argon2id et les demandes limitées en base.
Les compteurs disposent d'un pool autonome de deux connexions SQL au maximum,
sans débordement : leur commit reste possible lorsque les requêtes retiennent
toutes les connexions métier. Le nombre de connexions à prévoir par processus
est donc de 15 pour les requêtes et de 2 supplémentaires pour les quotas.
Les deux pools utilisent le même rôle applicatif et TLS vérifié.

Hachages et vérifications partagent une seule place Argon2 par processus, avec
les paramètres inchangés (64 Mio, trois passages). Une capacité occupée reçoit
**503** avec le code `password_processing_busy` et `Retry-After: 1`, sans attendre
dans une file de threads. Le refus annule la mutation et laisse les liens email
réutilisables ; la saisie du formulaire reste disponible pour réessayer.
La connexion réserve cette capacité avant de rechercher le compte : une adresse
connue et une adresse inconnue reçoivent le même refus lorsqu'elle est occupée.
Cette première lecture ne verrouille pas le compte. Après la comparaison et un
éventuel rehachage, Argon2 est libéré avant la relecture SQL avec `FOR UPDATE NOWAIT`.
Si un export ou une autre transaction verrouille ce compte, la connexion retourne
**503** `account_busy` avec `Retry-After: 1`, sans retenir les autres connexions.
L'email, l'activité et l'empreinte sont recontrôlés sous verrou : une modification
concurrente rend la preuve ancienne inutilisable. L'export conserve son instantané
cohérent et ses contrôles privés ; le formulaire de connexion permet de réessayer.

Les actions privées permettent le changement du mot de passe et de l'email après
vérification du mot de passe actuel. Le nouvel email exige les preuves des deux
boîtes. Une réussite renouvelle le navigateur courant sans repousser son échéance
absolue, ferme les autres sessions et invalide les anciens liens.

Les choix fonctionnels et la mise en œuvre validés le 8 octobre 2026 sont détaillés
dans [l'authentification commune](../crin-serein-doc/authentification.md).
Les chevaux et soins restent hors de ce chantier.

```powershell
# Ajouter la boîte de développement Mailpit, sans envoyer d'email à un destinataire réel.
docker compose -f compose.yaml -f compose.mail-local.yaml up --build -d --wait
```

Ouvrir le web sur <http://127.0.0.1:5174> et la boîte sur <http://127.0.0.1:8026>.
Le [guide de test](../crin-serein-doc/guides/tester-authentification.md) décrit le parcours
complet, les expirations, la révocation et les contrôles PostgreSQL isolés.
Sans transport explicite, les demandes nécessitant un email sont refusées avant mutation.
`compose.smtp.yaml` prépare un fournisseur STARTTLS vérifié et un secret réservé à l'API,
sans le configurer ni l'activer lors des essais.

## Configuration des rappels validée

La première étape des [rappels](../crin-serein-doc/rappels.md) est implémentée le
13 octobre 2026 à la demande de l'utilisateur. `0008_care_reminders` ajoute les
échéances, séparées des soins réalisés, avec date et fréquence facultative en jours,
semaines ou mois. `0009_automatic_reminders` ajoute **Après le dernier soin** et
l'unité année. Le calcul suit la date réelle maximale du même cheval et type,
y compris après correction ou suppression. Sans premier soin, le réglage reste
en attente. `GET /care-reminders` consulte le compte avec filtres de cheval
et de type ; `POST /horses/{horse_id}/care-reminders` enregistre après commit, et
le détail se relit sous ce même chemin suivi de l'identifiant. Un aperçu est
accessible sous `/preview` ; `PUT` modifie et `DELETE` désactive un rappel.
`GET /care-reminders/preview` prévisualise tous les chevaux du compte et
`POST /care-reminders/automatic` enregistre une règle générale persistante avec
`0010_general_reminders`. Les chevaux actuels et futurs l’héritent, sauf lorsqu’un
réglage spécifique du même type est présent. Supprimer ce dernier retrouve le
réglage général actuel. `GET /care-reminders/general` présente ces règles communes
et `DELETE /care-reminders/general/{id}` retire seulement le réglage général.
À la demande suivante, `POST /care-reminders/automatic` refuse un réglage général
déjà présent avec `409 general_reminder_already_configured`, sans changer sa durée
ni ses échéances. `PUT /care-reminders/general/{id}` permet sa modification explicite
avec les mêmes contrôles de responsable, de CSRF et de confirmation du commit.
Le message d'un doublon individuel ou général indique où modifier le rappel.
Ce correctif est validé par l'utilisateur le 16 octobre 2026.
Une seule règle automatique existe par cheval et type. Les sessions, CSRF,
contrôles SQL et refus publics sont réutilisés. La suppression du cheval retire ses
rappels par cascade. Ces contrats et la présentation web sont validés le 14 octobre 2026 ;
les notifications et le parcours de réalisation depuis un rappel restent à développer.

Pour les rappels individuels et les règles générales, utiliser l'UUID `revision`
du réglage dans le corps du `PUT` ou l'en-tête `X-Revision` du `DELETE`.
Une révision dépassée reçoit `409 reminder_revision_conflict`.
Les échéances héritées portent la révision de leur règle générale. Un soin qui
recalcule une échéance laisse la révision du réglage intacte.
Une règle générale appartient au compte. Pour la créer, `FOR KEY SHARE` garantit
la présence d'au moins un cheval jusqu'au commit, sans renouveler sa révision.
Si le dernier cheval a déjà été supprimé, la création reçoit `422` sur `horse_id`.
Une règle déjà créée reste applicable aux futurs chevaux.
La migration `0018_care_reminder_revisions` initialise les soins et rappels existants.
Appliquer la migration avant de déployer l’API et livrer la version web compatible
dans la même mise en production.

La consultation des rappels est paginée en SQL : `/care-reminders` retourne
`{ items, total, offset, limit }`, avec 25 résultats par défaut et 100 au maximum.
Le calcul de date et les priorités précèdent la pagination. `due_date` filtre
une journée et `undated=true` les règles sans date. `/care-reminders/calendar`
résume le seul `month=AAAA-MM` demandé. Après les contrôles d'accès et de filtres,
une seule instruction SQL fournit les compteurs complets, au plus deux aperçus par
jour et le total sans date, y compris pour un mois vide. Elle écarte les rappels
ponctuels hors du mois avant de réunir les règles et partage le calcul du dernier
soin entre les rappels spécifiques et hérités. Les calculs restent cohérents avec
les aperçus Python aux fins de mois et aux bornes calendaires. Cette optimisation
ne nécessite aucune migration.

## Démarrage avec Docker

Sur une nouvelle machine, générer les secrets et certificats locaux avec l'outil dédié.
Les mots de passe et clés restent dans `.secrets/`, ignoré par Git et exclu des images.
Le `.env` contient uniquement les noms, les ports et les chemins.

```powershell
# Créer la configuration locale sans afficher ni remplacer les secrets existants.
docker compose run --build --rm --no-deps init-local

# Préparer les droits et migrations, puis lancer l'API et PostgreSQL.
docker compose up --build -d --wait
```

- Swagger : <http://localhost:8001/docs>.
- Santé du processus : <http://localhost:8001/health>.
- Connexion PostgreSQL : <http://localhost:8001/health/ready>.
- PostgreSQL : réseau Docker privé, sans port publié par défaut.

Le port API `8001` est publié sur la machine locale par défaut. Pour un client SQL ou
une API lancée depuis Windows, ajouter `-f compose.yaml -f compose.db-local.yaml`
aux commandes Compose : PostgreSQL devient accessible sur `127.0.0.1:5434`, avec TLS.
Ces ports évitent ceux d'AionFit et sont réglables dans `.env`.

Après une mise à jour ajoutant des migrations, le rechargement des sources de
l'API ne met pas la base à jour. Le service ponctuel `migrations` déjà terminé
doit être relancé explicitement. Pour la pile locale avec Mailpit déjà démarrée :

```powershell
# Appliquer les nouvelles migrations à la base locale existante.
docker compose -f compose.yaml -f compose.mail-local.yaml run --rm --no-deps migrations alembic upgrade head
```

Le [guide des soins](../crin-serein-doc/guides/tester-soins.md#soins-indisponibles-en-local)
décrit le diagnostic si les chevaux fonctionnent mais que les soins sont indisponibles.

### Première installation hors démo

Une fois l'API démarrée et les migrations appliquées, exécuter cette commande
depuis la racine du backend dans un terminal interactif.

```powershell
# Conserver le terminal interactif pour la saisie masquée. Ne pas ajouter -T.
docker compose exec api python -m scripts.bootstrap_admin
```

1. Saisir une adresse libre dont vous avez vérifié la maîtrise, puis confirmer
   avec `OUI`. Cette attestation de l'exploitant remplace la vérification par
   email pour ce seul compte. Saisir deux fois le mot de passe de 15 à 128
   caractères. La commande crée un administrateur actif sans ouvrir de session.
2. Démarrer le frontend avec `pnpm dev`, puis se connecter sur
   <http://127.0.0.1:5174/connexion>. Ouvrir **Administration → CGU**, créer une
   version, la relire et la publier. Un brouillon seul garde les inscriptions
   fermées. L'administrateur doit lui aussi accepter les CGU publiées.
3. Pour tester les inscriptions en local, activer
   [Mailpit](#authentification-validée). Vérifier dans un navigateur déconnecté
   que <http://127.0.0.1:8001/auth/registration-status> renvoie
   `{"status":"open"}` et que la demande de lien fonctionne.

La commande refuse la démo, une adresse déjà occupée et toute base contenant
déjà un administrateur ou un compte vérifié. Les anciennes demandes sans
confirmation restent intactes. Utiliser une autre adresse libre si nécessaire.
Pour attribuer un rôle à un compte déjà vérifié, voir
[Administration des comptes](#administration-des-comptes).

L'API vérifie à nouveau les conditions à chaque inscription et renvoi de lien.
Sans CGU publiées (`terms_unavailable`) ou sans transport email configuré
(`email_unavailable`), elle répond `503` avant toute création de compte ou de lien.
L'état `open` indique ces deux prérequis techniques. Il ne garantit ni la remise
effective des messages ni la finalisation des autres documents d'information.

## Export et suppression du compte

Le [parcours détaillé](../crin-serein-doc/suppression-export.md) ajoute l'export ZIP
JSON/CSV et la fermeture des accès dès confirmation. La purge est programmée
après sept jours ; un rappel remis tardivement repousse l'échéance pour garantir
24 heures de préavis. Le support peut annuler depuis l'administration.

Appliquer `0013_account_deletion` avant de relancer l'API. Configurer
`ACCOUNT_SUPPORT_EMAIL` avec un vrai contact en production et garder
`ACCOUNT_JOBS_ENABLED=true`. La tâche reprend les demandes au démarrage puis toutes
les `ACCOUNT_JOBS_INTERVAL_SECONDS` secondes, 60 par défaut. Le transport SMTP
doit être actif. L'adresse `.test` est réservée à Mailpit local.
Chaque passage sélectionne au plus cent actions réellement dues : premier avis,
rappel non encore remis ou purge après son préavis de 24 heures. Les comptes
déjà avertis qui attendent simplement leur échéance ne prennent aucune place
dans ce lot et ne retardent pas les nouveaux emails.

Les [essais dédiés](../crin-serein-doc/guides/tester-suppression-export.md) couvrent
export, révocation, annulation et pannes. `python -m scripts.account_deletions`
propose `process`, `export-registry` et `replay-registry`. Configurer la copie du
registre hors des sauvegardes et la surveillance de la boîte d'annulation avant
une ouverture réelle ; ces outils ne créent pas de stockage de production.

### Ressources des exports volumineux

L'export conserve son format ZIP 1, ses JSON/CSV complets et son instantané PostgreSQL
`REPEATABLE READ`. Les requêtes lisent uniquement les colonnes exportables par lots
de cent lignes ; les textes de CGU et les photos sont lus un par un. Les JSON et CSV
partagent une seule lecture de chaque table. Les lignes du carnet ne sont pas accumulées
en objets ORM ou en tableaux complets ; les champs secrets restent exclus de l'archive.

Le JSON et le ZIP ont chacun un tampon de **1 Mio**, puis basculent vers un fichier
temporaire privé, sans URL publique. Le JSON temporaire est fermé à la fin de la
préparation ; le ZIP est fermé après l'envoi, y compris sur déconnexion, annulation
ou erreur. L'envoi utilise des blocs de **64 Kio** et ne garde aucune connexion ni
aucun verrou SQL après le commit. Ces tailles de tampon ne représentent pas la
mémoire totale : un lot SQL, une photo et les métadonnées ZIP occupent aussi de la place.

| Réglage | Valeur par défaut | Portée |
| --- | --- | --- |
| `DATA_EXPORT_MAX_BYTES` | 67 108 864 (64 Mio) | Somme des membres non compressés et plafond du ZIP final |
| `DATA_EXPORT_MAX_ROWS` | 100 000 | Compte, lignes de toutes les tables et photos ; une ligne reprise en CSV n'est pas recomptée |
| `DATA_EXPORT_TIMEOUT_SECONDS` | 20 | Préparation, vérifiée entre les opérations et appliquée aux commandes/FETCH PostgreSQL |
| `DATA_EXPORT_DOWNLOAD_SECONDS` | 60 | Durée maximale de l'envoi ASGI, avant fermeture du fichier et de la capacité |

Une seule réservation par processus couvre préparation et téléchargement : un
second export reçoit `503 data_export_busy` avec `Retry-After: 1`, sans attendre un
verrou ou un thread libre. Les octets sont comptés avant compression ; une archive
très compressible ne contourne pas le budget. Le nombre de lignes borne aussi les
entrées et métadonnées ZIP. Les plafonds d'octets et de lignes sont indépendants.

Un dépassement de volume retourne `413 data_export_too_large`, un dépassement de
préparation `503 data_export_timed_out`, avant tout téléchargement. Aucune donnée
n'est retirée pour faire tenir l'archive. Le délai SQL local disparaît au commit ou
au rollback. Une expiration pendant l'envoi interrompt le transfert ; la longueur
annoncée permet au client de détecter qu'il est incomplet. Les fichiers sont supprimés
à la fermeture, y compris si la préparation échoue faute de stockage temporaire.

`tests/test_data_export_limits.py` couvre les lots, le débordement des deux tampons,
les limites exactes, les photos, les pannes et les déconnexions. Les tests PostgreSQL
vérifient l'instantané, l'attente SQL bornée et la libération des verrous avant un
téléchargement lent. Le web réserve 90 secondes aux ZIP avec les réglages par défaut ;
les autres demandes gardent leur délai de dix secondes.

## Entretien des dépendances

La mise à jour du 20 décembre 2026 associe FastAPI `0.168.3`, Uvicorn `0.58.0`,
Pydantic `2.14.4`, Pydantic Settings `2.16.4`, SQLAlchemy `2.1.10` et Psycopg
`3.3.10` sur Python `3.13`. Les contrôles utilisent Pytest `9.2.0`, HTTPX2
`2.18.1`, Ruff `0.17.8` et Mypy `2.5.0`. Les versions directes sont fixées
dans `pyproject.toml`. Poetry verrouille aussi les dépendances transitives
dans `poetry.lock`.

Les [notes de migration FastAPI](https://fastapi.tiangolo.com/release-notes/)
signalent des changements de validation des paramètres et des corps JSON. Les tests
HTTP, les contrôles de typage et la pile PostgreSQL isolée servent à vérifier la
compatibilité de ces mises à jour avec les contrats de l'application.

## Limites HTTP et traitement des photos

L'API et le relais Caddy limitent chaque corps HTTP à **8 Mio**, soit 8 388 608
octets. Ce plafond laisse passer une photo de 5 Mio encodée en base64 avec les
champs de sa fiche. L'API vérifie la taille annoncée puis compte les octets reçus,
y compris sans `Content-Length` ou avec une longueur incorrecte. Un dépassement
retourne **413** avant le parseur JSON et les dépendances SQL ou d'authentification.

Les corps de toutes les requêtes partagent un budget de **32 Mio d'octets utiles**
par processus, conservé jusqu'à la fin de leur traitement. Une allocation qui
dépasserait ce budget est refusée immédiatement par **503** `request_processing_busy`
avec `Retry-After: 1`. Les petits corps utilisent la capacité restante et les
lectures sans corps ne consomment pas ce budget. Déconnexion, erreur et annulation
libèrent les octets réservés. Ce budget borne les corps bruts, pas la mémoire totale
du processus : JSON, réponses, photos et Argon2 ont leurs propres allocations.

Un délai total de **30 secondes** s'applique à la réception, même si des fragments
continuent d'arriver ; son dépassement donne **408** `request_body_timeout`.
Caddy applique également ce délai, avec 10 secondes pour les en-têtes. Les entrées
Uvicorn Docker et Railway limitent connexions et tâches HTTP à **64** ; le backlog
de la socket ne remplace pas cette borne. Les formulaires conservent leur saisie
après ces refus temporaires.

Le décodage et le réencodage des photos ont lieu dans le thread de la route,
après les contrôles d'accès. **Une seule conversion par processus** est autorisée.
Une demande concurrente reçoit **503** avec `Retry-After: 1` ; elle ne prend pas
place dans une file de threads en attente. Une photo invalide garde le refus
**422** sur le champ `photo`. Le formulaire conserve sa saisie pour permettre un
nouvel essai. Les limites de 5 Mio et 20 millions de pixels restent appliquées.

## Fichiers privés et contexte Docker

Conserver les valeurs locales dans `.env` et les mots de passe et certificats dans
`.secrets/`. Placer les sauvegardes PostgreSQL dans `backups/`, en particulier les
archives sans extension reconnaissable. Le fichier `.gitignore` couvre aussi les
exports Railway, les clés et les sauvegardes SQL compressées dans les sous-dossiers.
Seul le modèle `.env.example` à la racine est destiné au partage.

Avant publication, `git ls-files --cached --ignored --exclude-per-directory=.gitignore`
permet de repérer les fichiers déjà suivis qui correspondent aux exclusions du projet.
Une nouvelle règle ne retire aucun fichier de l'historique. Ces contrôles se fondent
sur les noms des fichiers et ne détectent pas un secret écrit dans le code.

Les trois Dockerfiles utilisent la racine du backend. Le fichier `.dockerignore`
autorise uniquement les sources, ressources et scripts nécessaires aux images.
Lors de l'ajout d'une ressource, vérifier son chemin dans cette liste et les
instructions `COPY` du Dockerfile concerné. Le modèle `.env.example` reste sur
l'hôte. Compose et `init-local` y accèdent en dehors de la construction des images.

Le test Git s'exécute avec les tests Python habituels. Pour vérifier aussi le
contexte Docker, définir `CRIN_TEST_DOCKERIGNORE=1` et exécuter
`python -m pytest tests/test_file_exclusions.py`. Ce test utilise des fichiers
fictifs dans un dossier temporaire et une image vide, sans démarrer de service.

## Détection de secrets

### Contrôle Gitleaks

À chaque push et pull request, le contrôle **Gitleaks** analyse tous les commits
accessibles depuis `HEAD`, y compris les fusions. Il peut ainsi repérer un secret
supprimé entre deux commits. Les branches sans lien avec la révision testée et les
fichiers locaux non commités restent hors de cette analyse.

La CI utilise [Gitleaks 8.30.1](https://github.com/gitleaks/gitleaks/releases/tag/v8.30.1)
avec ses règles intégrées. Seul le dossier `.git` est monté en lecture seule.
Les fichiers d'exclusion de la contribution et les commentaires qui demandent
d'ignorer une ligne ne peuvent donc pas masquer une alerte. La CI ne publie
aucun rapport ni extrait du code détecté.

Pour examiner la révision concernée depuis la racine d'un clone complet avec
Docker en mode Linux, lancer cette commande dans PowerShell. Le téléchargement
initial de l'image précède l'analyse hors réseau.

```powershell
# L'empreinte doit rester identique à celle du contrôle Gitleaks dans ci.yml.
$image = 'ghcr.io/gitleaks/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f'
$gitDir = git rev-parse --absolute-git-dir
docker run --rm --network=none --read-only `
  --env GIT_CONFIG_COUNT=1 --env GIT_CONFIG_KEY_0=safe.directory --env GIT_CONFIG_VALUE_0=/repo `
  --mount "type=bind,source=$gitDir,target=/repo,readonly" `
  $image git --no-banner --no-color --redact=100 --ignore-gitleaks-allow `
  --log-opts="--full-history --diff-merges=first-parent HEAD" /repo
```

Vérifier que le bilan affiche des commits analysés et aucune erreur Git.
Pour localiser une alerte, ajouter `--verbose` après `git` dans la commande Docker.
Garder cette sortie locale, car elle peut contenir des métadonnées privées.
Si un secret réel a été enregistré, [le révoquer ou le renouveler](https://docs.github.com/en/code-security/tutorials/remediate-leaked-secrets/remediating-a-leaked-secret)
puis traiter les commits concernés avant toute publication. La suppression dans
un nouveau commit laisse la valeur dans l'historique.

### Identifiants de test et de démonstration

Les mots de passe des comptes fictifs de tests sont générés à chaque processus dans
`tests/auth_support.py`. Les anciennes valeurs versionnées servaient uniquement aux
scénarios automatisés.

Les constantes `DEMO_EMAIL` et `DEMO_PASSWORD` de `src/crin_serein/demo/access.py`
sont des identifiants volontairement publics, également présents dans le frontend
de démonstration. Ils ouvrent le carnet synthétique sur une base dédiée, avec le rôle
`user`. L'adresse ne correspond à aucune boîte email ; les parcours personnels et
administratifs sont fermés en mode démo.

Pour une alerte GitGuardian sur ces valeurs, vérifier le fichier et l'usage indiqués
dans l'incident : classer un ancien mot de passe de test avec **Ignore → Test credential**,
et les identifiants publics de la démo avec **Ignore → False positive (not a secret)**.
Le [classement de chaque incident](https://docs.gitguardian.com/internal-repositories-monitoring/remediate/overview)
dans le tableau de bord traite aussi ses occurrences historiques et les prochaines
occurrences de la même valeur.

## Préparer une copie publique sans adresse personnelle

L'historique privé conserve les adresses des anciens auteurs et des créateurs de
tags. Garder ce dépôt privé. La préparation se fait dans un **nouveau dossier**
et laisse les branches, les tags et la configuration distante de la source intacts.

Pour les nouveaux commits du backend, définir `user.name` et `user.email` avec
`git config --local` dans le dépôt concerné. Utiliser le pseudonyme et
[l'adresse noreply du compte GitHub](https://docs.github.com/en/account-and-profile/reference/email-addresses-reference).
Ce réglage concerne uniquement cette copie de travail. Après un nouveau clonage,
vérifier à nouveau l'identité avant de créer un commit.

Depuis la racine du backend, choisir la branche et le dernier commit à reprendre.
Le script lit uniquement les fichiers du commit courant. Les modifications en
cours, même ajoutées à l'index, et les secrets locaux ignorés restent en dehors
de la copie.

```powershell
# Contrôler la branche et le contenu déjà enregistré avant la préparation.
git status --short --branch
git log -1 --oneline

# Choisir un dossier voisin qui n'existe pas encore. Aucune connexion à GitHub.
.\.venv\Scripts\python.exe scripts/prepare_public.py ..\crin-serein-back-public

# La copie doit avoir une seule branche main, un seul commit et aucun dépôt distant.
git -C ..\crin-serein-back-public for-each-ref --format="%(refname)"
git -C ..\crin-serein-back-public rev-list --all --count
git -C ..\crin-serein-back-public remote
```

Le script reprend les fichiers et leurs modes Git sans importer les anciens
commits. Il refuse notamment les adresses des auteurs et des créateurs de tags
privés recopiées dans le contenu, les clés privées aux extensions courantes,
les fichiers `.env` et le dossier `.secrets`. L'exemple `.env.example` est conservé.
Si un fichier suivi correspond aux règles du `.gitignore` du commit, le script
refuse de créer la copie, même si ce fichier a été ajouté avec `git add -f`.
Ces vérifications ciblées complètent la recherche de secrets et la relecture du
contenu. Avant toute publication, contrôler la copie et utiliser uniquement son
historique pour le nouveau dépôt distant.

## Contrôles du backend

```powershell
# Les outils sont disponibles dans l'image de développement utilisée par Compose.
docker compose exec api python -m pytest
docker compose exec api ruff check src tests scripts alembic
docker compose exec api ruff format --check src tests scripts alembic
docker compose exec api mypy
docker compose run --rm migrations alembic check

# Tester aussi les droits SQL effectifs et les refus de connexions non sûres.
docker compose run --build --rm database-tests
```

Le guide détaillé de développement et de configuration se trouve dans
`crin-serein-doc/guides/developper-le-backend.md`.
Le détail des droits, des secrets et de TLS est documenté dans
`crin-serein-doc/guides/securiser-postgresql.md`.

## Vérifications automatiques

Le workflow [backend](.github/workflows/ci.yml) lance trois contrôles indépendants
à chaque push et pull request. [Gitleaks](#contrôle-gitleaks) recherche les secrets
dans l'historique de la révision. Les tests hors PostgreSQL, Ruff et Mypy utilisent
Python 3.13 et Poetry 2.5.1.
Le troisième contrôle construit les images Docker et teste Alembic, les permissions PostgreSQL,
TLS et les parcours d'authentification simultanés dans une pile jetable. Après
un premier démarrage et le retour à `0001_initialize_backend` sur la base vide,
le script charge des données fictives au niveau de `0016_horse_sex_length`.
Il teste leur migration vers `head`, leur conservation lors du retour à `0016`
puis une nouvelle remontée. Les vérifications couvrent les valeurs historiques,
les révisions initialisées à partir des UUID existants, les contraintes SQL et
l'index des sessions révoquées. Ces données sont ensuite retirées avant les
autres tests PostgreSQL.
Les dépendances restent installées depuis `poetry.lock`.

```powershell
# Reproduire le job Docker dans une copie temporaire, sans utiliser les secrets ou services locaux.
python scripts/verify_ci.py
```

Docker doit utiliser des conteneurs Linux avec Compose 2.24.4 ou supérieur. Le script
retire les ports et montages de sources avec [compose.ci.yaml](compose.ci.yaml), vérifie
l'isolation avant toute création, puis nettoie les seules ressources du projet temporaire.
Il arrête l'API temporaire avant les retours Alembic. Les témoins historiques de
`tests/migration_fixtures.py` sont comparés aux lignes du schéma réel par
`tests/populated_migrations.py`, avec le rôle API limité.
Le fonctionnement détaillé et les contrôles à confirmer sur GitHub sont décrits dans
le [guide commun](https://github.com/Etoiline/crin-serein-doc/blob/dev/guides/verifications-github-actions.md).

## Lire le code commenté

Les routes de `src/crin_serein/api/` relient les dépendances HTTP, les schémas
et les services métier. Les commentaires expliquent les choix à préserver lors
d'une modification, comme l'ordre des verrous, le renouvellement des sessions
et la transaction autonome des quotas. Les sections dédiées donnent les valeurs
par défaut des réglages et les procédures d'exploitation.

Les migrations expliquent la transition historique et les limites du retour de schéma.
Les tests précisent ce qu'ils démontrent avec SQLite ou PostgreSQL, et les configurations
décrivent les frontières de réseau et de secrets. Le verrou Poetry conserve uniquement
des explications dans son en-tête : ses résolutions restent générées par l'outil.

L'assemblage HTTP et les parcours publics sont répartis selon leurs responsabilités :

| Module | Responsabilité |
| --- | --- |
| `main.py` | Fabrique d'application, ressources injectées, traitements périodiques et arrêt |
| `api/auth.py` | Routes publiques, signatures, dépendances de sécurité et statuts HTTP |
| `api/auth_responses.py` | Contrats OpenAPI communs à l'authentification et aux coordonnées privées |
| `auth/registration_services.py` | Inscription, renvoi de preuve et confirmation avec accord CGU |
| `auth/session_services.py` | Préparation CSRF, connexion et déconnexion |
| `auth/recovery_services.py` | Demande de récupération et remplacement confirmé du mot de passe |
| `auth/services.py` | Primitives communes de session, lien, quota et révocation |
| `auth/maintenance.py` | Purge périodique des compteurs expirés par lots bornés |
| `auth/data_export.py` et `auth/export_resources.py` | Construction du ZIP, budgets de préparation et fermeture des fichiers après envoi |
| `auth/notifications.py` | Composition et planification des messages après commit |
| `core/middleware.py` | Relais authentifié, en-têtes privés, délai public et ordre des protections |
| `core/errors.py` et `core/http_paths.py` | Rendu des erreurs et sélection des champs publics par chemin |

Les services de parcours reçoivent la session SQL, les réglages et le contexte de la
demande. Ils conservent l'ordre des quotas autonomes, des verrous et des commits ; les
messages ne sont planifiés qu'après confirmation. Les routeurs de compte et
d'administration utilisent les aides email directement, sans importer `api/auth.py`.
Les tests d'horloge et de concurrence remplacent les fonctions du service réellement
exécuté, tout en continuant à traverser les routes HTTP.

## Quotas et maintenance des compteurs

Chaque contrôle de quota exécute un seul `INSERT ... ON CONFLICT ... RETURNING`,
contre un `DELETE` global suivi de cet incrément auparavant. L'écriture atomique et
son commit autonome sont conservés ; une fenêtre expirée repart à un dès la demande
suivante, même si sa ligne n'a pas encore été purgée. Les refus restent comptabilisés
et les limites IP, email et démo gardent leurs seuils et durées.

`auth/maintenance.py` nettoie les compteurs avec le pool métier, sans utiliser les
connexions réservées aux quotas. `RATE_LIMIT_CLEANUP_ENABLED=true` active cette tâche
au démarrage, indépendamment de `ACCOUNT_JOBS_ENABLED`, du transport email et du mode
démo. Elle s'arrête avant la fermeture des moteurs SQL. Elle retire au maximum
`RATE_LIMIT_CLEANUP_BATCH_SIZE=1000` lignes par passage, puis attend
`RATE_LIMIT_CLEANUP_INTERVAL_SECONDS=60` secondes. Un retard se résorbe sur plusieurs
passages ; une panne est signalée sans paramètres SQL et retentée au prochain passage.
Ces bornes s'appliquent à chaque processus API ; plusieurs workers peuvent donc
nettoyer simultanément des lots distincts.

La sélection utilise l'index d'expiration existant, sans migration. Sur PostgreSQL,
`FOR UPDATE SKIP LOCKED` évite d'attendre les compteurs déjà verrouillés et coordonne
les workers. La suppression recontrôle l'expiration pour préserver une fenêtre
renouvelée. Le traitement des suppressions de comptes ne purge plus ces compteurs.
Les paramètres acceptent un intervalle de 1 à 3 600 secondes et un lot de 1 à 10 000
lignes ; désactiver la tâche intégrée suppose de prévoir un nettoyage externe.

`tests/test_rate_limit_maintenance.py` vérifie le coût SQL, les bornes d'expiration,
les lots, le renouvellement concurrent, la reprise après panne et le cycle de vie.
Le scénario dédié de `tests/test_auth_postgres.py` vérifie les verrous sur le moteur
réel. Les autres applications de test désactivent la tâche automatique, y compris
l'API de santé de la pile CI, pour laisser ces scénarios piloter leur horloge.

## Purge des sessions et des liens d'authentification

La création d'une session ou d'un lien et le changement d'email réservent leurs
écritures au compte et à l'accès concernés. La révocation, l'expiration et la
consommation des preuves sont contrôlées directement lors de leur utilisation.
Une déconnexion ou une rotation confirme la révocation de l'ancienne session,
y compris lorsque la maintenance supprime la ligne après le contrôle CSRF.

`auth/maintenance.py` nettoie quatre catégories avec des transactions séparées.

- Les sessions dont la date de révocation est atteinte.
- Les sessions dont l'échéance absolue est atteinte.
- Les jetons de vérification ou de récupération dont l'échéance est atteinte.
- Les demandes de changement d'email dont l'échéance est atteinte.

`AUTH_CLEANUP_ENABLED=true` active cette tâche au démarrage, même en démo et
avec le transport email désactivé. Elle retire au maximum
`AUTH_CLEANUP_BATCH_SIZE=1000` lignes par catégorie et attend
`AUTH_CLEANUP_INTERVAL_SECONDS=60` secondes avant le passage suivant. Les limites
de réglage sont de 1 à 10 000 lignes et de 1 à 3 600 secondes. Les tâches de
nettoyage des accès et des quotas disposent chacune de leur propre cadence.
Ces limites s'appliquent à chaque processus API.
Une panne est journalisée sans donnée privée et le nettoyage reprend au passage suivant.

Les sélections utilisent les index d'expiration existants et l'index partiel des
sessions révoquées ajouté par `0019_auth_cleanup_index`. Sur PostgreSQL, le
verrou `FOR UPDATE SKIP LOCKED` écarte les lignes déjà occupées par une autre
transaction. La suppression vérifie de nouveau le critère du lot avant le commit.
Les tests exercent les limites, les refus d'accès avant purge, une révocation
concurrente et les verrous PostgreSQL. La configuration des tests désactive les
purges automatiques pour piloter ces scénarios avec des horloges fixes.

## Lectures privées et coût SQL

L'identification lit le compte et sa session dans une même jointure. Le renouvellement
d'activité utilise un `UPDATE` conditionnel suivi d'un commit avant la route. Il contrôle
encore la révocation et les échéances à l'instant de référence de la requête.
La date `last_seen_at` retient atomiquement l'activité la plus récente, même si
les requêtes d’une même session terminent dans le désordre. La clause `RETURNING`
alimente la réponse de session avec la date effectivement enregistrée, et la
limite absolue plafonne toujours l’échéance d’inactivité.

Chaque requête possède sa session SQLAlchemy. Pour `GET` et `HEAD`, le commit d'activité
conserve les objets déjà vérifiés afin d'éviter leur rechargement implicite ; la requête
suivante relit toujours la base. Les écritures gardent l'expiration ORM après commit et
les opérations sensibles conservent leurs relectures sous verrou. Le contrôle des CGU
compare le seuil publié et le dernier accord dans une seule instruction SQL, sans cache.

Les tests HTTP sur base SQLite éphémère, avec des CGU publiées et acceptées, couvrent les
budgets suivants, hors commandes de transaction :

| Lecture sans filtre | Avant | Après |
| --- | --- | --- |
| Liste de chevaux vide `/horses` | 8 | 5 |
| Session `/auth/me` | 7 | 3 |
| Liste administrative `/admin/users` | 8 | 5 |

Ces nombres incluent les contrôles d'accès, l'activité et les données de la page. Ils ne
constituent pas une mesure de latence PostgreSQL. `tests/test_private_read_queries.py`
vérifie ces plafonds, la persistance de l'activité et une révocation confirmée depuis une
autre connexion avant le renouvellement. Les tests PostgreSQL exercent aussi deux
requêtes simultanées du même cookie dont les renouvellements sont confirmés
dans l'ordre inverse de leur arrivée.

## Dépôts associés

- [Application web](https://github.com/Etoiline/crin-serein-front)
- [Application mobile](https://github.com/Etoiline/crin-serein-mobile)
- [Documentation commune](https://github.com/Etoiline/crin-serein-doc)

Les développements se font sur `dev`. La branche `main` sert de référence stable.
