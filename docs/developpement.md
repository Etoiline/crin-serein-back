# Développer et tester l’API

[Retour au README](../README.md) · [Contrats du carnet](api.md) · [Exploitation](exploitation.md)

Les commandes se lancent à la racine du dépôt. Le [démarrage Docker](../README.md#démarrage-rapide)
fournit les outils de développement dans le conteneur `api`. Pour travailler sur l’hôte,
utiliser Python 3.13 et installer Poetry 2.5.1 hors de l’environnement du projet. Les dépendances
directes figurent dans [pyproject.toml](../pyproject.toml). Le fichier [poetry.lock](../poetry.lock)
fixe aussi les versions transitives.

## Tests sur l’hôte

Les tests HTTP créent une base SQLite éphémère. Les scénarios qui attendent un
email injectent leur propre boîte fictive. Dans un terminal qui exporte déjà
`EMAIL_MODE`, utiliser `disabled` pour la durée de ces tests. Dans la pile
Mailpit, la [commande Docker du README](../README.md#tests) limite ce réglage
au processus Pytest. Le serveur continue de remettre les emails de développement.

L’image de développement ne contient ni Git ni le client Docker. Les vérifications
des fichiers exclus demandent donc une exécution [sur l’hôte](#fichiers-privés-et-contexte-docker).

```powershell
# Laisser Poetry créer un environnement dédié. La synchronisation peut retirer
# les paquets qui ne font pas partie du verrou de ce projet.
poetry env use 3.13
poetry check --lock
poetry sync --with dev --no-root

# La suite HTTP utilise une base éphémère. Le marqueur exclut les essais SQL réels.
poetry run python -m pytest -m "not postgres" --strict-markers
poetry run ruff check src tests scripts alembic
poetry run ruff format --check src tests scripts alembic
poetry run mypy
```

Pour une modification de l’inscription, cibler les tests concernés avant la suite complète.

```powershell
# Les tests de concurrence PostgreSQL s’exécutent à part dans la pile jetable.
poetry run python -m pytest -m "not postgres" tests/test_bootstrap_admin.py tests/test_terms.py
```

## Migrations et intégration continue

Le [workflow backend](../.github/workflows/ci.yml) lance quatre contrôles indépendants
à chaque push et pull request. Il les rejoue le mardi à 03 h 17 UTC sur la branche
par défaut pour détecter les avis publiés depuis le dernier commit.
[Gitleaks](#contrôle-gitleaks) recherche les secrets dans l’historique.
[pip-audit](#audit-des-dépendances) examine les versions verrouillées.
Les tests hors PostgreSQL, Ruff et Mypy utilisent Python 3.13 et Poetry 2.5.1.

Le quatrième contrôle construit les images Docker et teste Alembic, les permissions PostgreSQL,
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
retire les ports et montages de sources avec [compose.ci.yaml](../compose.ci.yaml), vérifie
l'isolation avant toute création, puis nettoie les seules ressources du projet temporaire.
Il lance deux fois `init-local` avec les mêmes réglages que le démarrage rapide.
Il vérifie la conservation des secrets et, sous Linux, leur propriétaire et
leurs [permissions](exploitation.md#permissions-sous-linux). Le démarrage réel
de PostgreSQL, des migrations et de l’API vérifie ensuite la lecture des montages.
Il arrête l'API temporaire avant les retours Alembic. Les témoins historiques de
`tests/migration_fixtures.py` sont comparés aux lignes du schéma réel par
`tests/populated_migrations.py`, avec le rôle API limité.

Sur une pile locale déjà migrée, `docker compose run --rm --no-deps migrations alembic check`
compare le schéma courant et les métadonnées. Réserver les retours de version aux bases
jetables. Le [script de contrôle](../scripts/verify_ci.py) les exerce sur une base
vide puis peuplée, avec des données fictives.

## Tests de bout en bout

Avec Python 3.13, Git et Docker Compose 2.24.4 ou supérieur en mode Linux,
lancer la commande depuis le dépôt API. Choisir un clone du frontend
**de confiance**. Docker construit ses images et exécute ses tests.
La première construction télécharge aussi Chromium et ses bibliothèques.

```powershell
# Le chemin peut être absolu ou relatif au dossier courant.
python scripts/verify_ci.py --e2e ../crin-serein-front
```

Le [lanceur](../scripts/verify_ci.py) copie les sources de travail des deux dépôts,
y compris les ajouts non ignorés. Il écarte les fichiers `.env` locaux et génère
des secrets propres à l’essai. [Le complément Compose](../compose.e2e.yaml)
s’ajoute à la pile CI dans cette copie. Ne pas le superposer à la pile de développement.

1. PostgreSQL démarre dans un volume neuf. Les rôles, TLS et les migrations
   passent par les mêmes services que pour les vérifications SQL.
2. [L’amorçage de test](../tests/e2e_admin.py) réutilise la fonction qui crée
   le premier administrateur, uniquement sur la base de l’essai. Le navigateur
   publie les premières CGU avant d’inscrire un autre compte avec Mailpit.
3. Chromium utilise le site compilé et le relais Caddy sur leur boucle locale
   commune. Aucun port n’est publié. Le test vérifie le refus d’un accès direct
   à l’API, les opérations sur le carnet et la fermeture de session.

Le code de sortie signale aussi les erreurs de nettoyage. Même en cas d’échec
du scénario, le lanceur demande le retrait du volume, des conteneurs, des réseaux
et des images du projet temporaire. Aucun compte de développement n’est requis.

Les deux suites sont indépendantes. Sans `--e2e`, le lanceur reste utilisable
avec ce seul dépôt et vérifie les retours de migrations et la concurrence SQL.
Pour contrôler une évolution des deux applications, exécuter les deux commandes.

## Organisation du code

Les chemins suivants partent de [src/crin_serein](../src/crin_serein).
Les [routes](../src/crin_serein/api) valident les entrées et les dépendances.
Les modules métier gèrent les transactions et les droits sur les ressources.

| Module | Responsabilité |
| --- | --- |
| `main.py` | Fabrique d'application, ressources injectées, traitements périodiques et arrêt |
| `api/auth.py` | Routes publiques, signatures, dépendances de sécurité et statuts HTTP |
| `api/auth_responses.py` | Contrats OpenAPI communs à l'authentification et aux coordonnées privées |
| `auth/registration_services.py` | État des inscriptions, demande ou renvoi du lien et accord sur les CGU |
| `auth/session_services.py` | Préparation CSRF, connexion et déconnexion |
| `auth/recovery_services.py` | Demande de récupération et remplacement confirmé du mot de passe |
| `auth/services.py` | Primitives communes de session, lien, quota et révocation |
| `auth/maintenance.py` | Nettoyage des quotas, sessions et liens expirés par lots bornés |
| `auth/data_export.py` et `auth/export_resources.py` | Construction du ZIP, budgets de préparation et fermeture des fichiers après envoi |
| `auth/notifications.py` | Composition et planification des messages après commit |
| `core/middleware.py` | Relais authentifié, en-têtes privés, délai public et ordre des protections |
| `core/errors.py` et `core/http_paths.py` | Rendu des erreurs et sélection des champs publics par chemin |

Les services de parcours reçoivent la session SQL, les réglages et le contexte de la
demande. Ils conservent l'ordre des quotas autonomes, des verrous et des commits. Les
messages ne sont planifiés qu'après confirmation. Les routeurs de compte et
d'administration utilisent les aides email directement, sans importer `api/auth.py`.
Les tests d'horloge et de concurrence remplacent les fonctions du service réellement
exécuté, tout en continuant à traverser les routes HTTP.

## Lectures privées et coût SQL

L'identification lit le compte et sa session dans une même jointure. Le renouvellement
d'activité utilise un `UPDATE` conditionnel suivi d'un commit avant la route. Il contrôle
encore la révocation et les échéances à l'instant de référence de la requête.
La date `last_seen_at` retient atomiquement l'activité la plus récente, même si
les requêtes d’une même session terminent dans le désordre. La clause `RETURNING`
alimente la réponse de session avec la date effectivement enregistrée, et la
limite absolue plafonne toujours l’échéance d’inactivité.

Chaque requête possède sa session SQLAlchemy. Pour `GET` et `HEAD`, le commit d'activité
conserve les objets déjà vérifiés afin d'éviter leur rechargement implicite. La requête
suivante relit toujours la base. Les écritures gardent l'expiration ORM après commit et
les opérations sensibles conservent leurs relectures sous verrou. Le contrôle des CGU
compare le seuil publié et le dernier accord dans une seule instruction SQL, sans cache.

Les [tests de coût SQL](../tests/test_private_read_queries.py) couvrent les lectures
sans filtre sur SQLite, avec CGU publiées et acceptées. Les plafonds incluent
les contrôles d’accès et l’activité de la session, hors commandes de transaction.

| Lecture | Nombre maximal de requêtes |
| --- | --- |
| Liste de chevaux vide `/horses` | 5 |
| Session `/auth/me` | 3 |
| Liste administrative `/admin/users` | 5 |

Les tests PostgreSQL exercent aussi deux requêtes simultanées du même cookie dont les
renouvellements sont confirmés dans l’ordre inverse de leur arrivée.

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

La CI active le [test du contexte Docker](../tests/test_file_exclusions.py)
avec les tests hors PostgreSQL. Il utilise une image vide et des fichiers fictifs,
sans réseau ni service. Il vérifie aussi que les configurations GitHub restent
dans Git et hors du contexte Docker. Pour le reproduire sur l’hôte, définir
`CRIN_TEST_DOCKERIGNORE=1` puis lancer `poetry run python -m pytest tests/test_file_exclusions.py`.
Sans cette variable, le test Git reste actif et le test Docker est ignoré.

## Audit des dépendances

Le contrôle **Audit des dépendances Python** vérifie la cohérence de `poetry.lock`, puis
exporte les versions, empreintes et conditions de plateforme des dépendances
directes et indirectes, groupe `dev` compris. [pip-audit](https://pypi.org/project/pip-audit/2.10.1/)
interroge PyPI pour les versions applicables à la plateforme du contrôle.
Une alerte, même sans correctif publié, un export vide ou une analyse incomplète
font échouer le contrôle. Examiner l’avis et mettre à jour le verrou dès qu’un
correctif est disponible. L’audit ne modifie aucun fichier du projet.

Pour reproduire le contrôle sous Windows, utiliser Python 3.13 depuis la racine
du dépôt. Les conditions de plateforme peuvent sélectionner des paquets différents
sur le runner Linux.

```powershell
# Garder les outils de l’audit dans un dossier temporaire distinct du projet.
$audit = Join-Path ([System.IO.Path]::GetTempPath()) ("crin-audit-" + [guid]::NewGuid())
python -m venv $audit
& "$audit\Scripts\python.exe" -m pip install "poetry==2.5.1" "poetry-plugin-export==1.10.0" "pip-audit==2.10.1"
if ($LASTEXITCODE -ne 0) { throw "Installation des outils impossible" }

# Conserver les empreintes du verrou et désactiver la résolution par pip.
$export = Join-Path $audit "requirements.txt"
& "$audit\Scripts\poetry.exe" check --lock
if ($LASTEXITCODE -ne 0) { throw "Verrou incohérent" }
& "$audit\Scripts\poetry.exe" export --with dev --format requirements.txt --output $export
if ($LASTEXITCODE -ne 0 -or !(Get-Item $export).Length) { throw "Export manquant ou vide" }
& "$audit\Scripts\pip-audit.exe" --strict --require-hashes --disable-pip -r $export
```

## Mises à jour et protection des branches

[Dependabot](../.github/dependabot.yml) propose le lundi les mises à jour des
dépendances gérées par Poetry via l’écosystème `pip` et celles des actions GitHub.
Les PR de version ciblent `dev`. Examiner en particulier les versions majeures,
les modifications du verrou et les SHA des actions. Les commandes écrites dans
les étapes `run` et l’image Gitleaks restent à vérifier séparément.

Conserver le fichier sur la branche par défaut `main` et créer aussi `dev`.
Activer les alertes et les mises à jour de sécurité Dependabot dans les réglages
GitHub. Les [correctifs de sécurité](https://docs.github.com/en/code-security/reference/supply-chain-security/dependabot-options-reference#target-branch)
ciblent la branche par défaut. Reporter dans `dev` les corrections intégrées à `main`
avant la prochaine promotion.

Le [modèle de protection](../.github/rulesets/branches.json) est un fichier JSON
à [importer dans GitHub](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/managing-rulesets-for-a-repository#importing-a-ruleset).
Sa présence dans Git ne modifie aucun réglage distant.

1. Créer les branches `main`, `dev` et `demo` puis vérifier les noms des quatre
   contrôles après la première exécution de la CI.
2. Dans **Settings**, ouvrir **Rulesets**, puis **New ruleset → Import a ruleset**.
   Charger le fichier de ce dépôt, vérifier les branches et les contrôles requis,
   choisir **Active** et enregistrer avec **Create**.
3. Vérifier sur une PR que GitHub attend les résultats avant la fusion. Lors du
   renommage d’un job, mettre à jour le modèle et la règle déjà enregistrée.

La règle interdit la suppression et les envois forcés sur les trois branches.
Elle exige une PR à jour avec sa cible, les discussions résolues et tous les
contrôles du workflow. Chaque `context` reprend le nom affiché du job et
`integration_id` le rattache à GitHub Actions. La liste des dérogations est vide.
Le seuil de zéro approbation permet à une personne seule de fusionner sa PR une
fois les contrôles réussis.

## Signalements de sécurité

Consulter [la politique de sécurité](../SECURITY.md) avant de transmettre une
alerte. Si elle touche les deux applications, mentionner les deux composants
dans un seul rapport privé. Ne jamais copier le rapport dans un test, une
issue, un message de commit ou les journaux de la CI.

Sur un dépôt public, un administrateur peut [activer les signalements privés](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/configure-vulnerability-reporting/configure-for-a-repository)
dans **Settings → Advanced Security → Private vulnerability reporting**.
Vérifier depuis un compte sans droits d’administration que **Report a vulnerability**
affiche le [formulaire du projet](../.github/VULNERABILITY_REPORT.yml), sans le soumettre.
S’abonner aux alertes de sécurité pour recevoir les nouveaux signalements.

Dans les mêmes réglages, vérifier **Secret Protection** puis activer
[Push protection](https://docs.github.com/en/code-security/how-tos/secure-your-secrets/prevent-future-leaks/enable-push-protection)
pour bloquer les secrets reconnus avant leur arrivée dans le dépôt. Le contrôle
Gitleaks ci-dessous intervient après réception des commits par GitHub.

## Contrôle Gitleaks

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
`user`. L'adresse ne correspond à aucune boîte email. Les parcours personnels et
administratifs sont fermés en mode démo.

Lors d’une alerte GitGuardian, vérifier la provenance et l’usage de la valeur avant
de la classer. La catégorie **Test credential** concerne un ancien secret de test
fictif et **False positive (not a secret)** les identifiants publics de la démo.
Ne jamais réutiliser ces valeurs pour une boîte, un compte personnel ou un service.
Si la valeur a donné un accès réel, la révoquer ou la renouveler.

## Protéger son adresse dans Git

Pour les nouveaux commits du backend, définir `user.name` et `user.email` avec
`git config --local` dans le dépôt concerné. Utiliser le pseudonyme et
[l'adresse noreply du compte GitHub](https://docs.github.com/en/account-and-profile/reference/email-addresses-reference).
Ce réglage concerne uniquement cette copie de travail. Après un nouveau clonage,
vérifier à nouveau l'identité avant de créer un commit ou un tag annoté.
Consulter le [guide de contribution](../CONTRIBUTING.md#préparer-une-branche)
pour configurer le clone. Le réglage s’applique aux nouvelles opérations Git.
Pour vérifier l’historique existant, contrôler aussi les adresses des auteurs,
des personnes ayant enregistré les commits et des créateurs de tags.

### Créer un instantané facultatif sans historique

Le développement courant se poursuit dans le dépôt d’origine. Pour extraire
uniquement l’état d’un commit dans un nouveau dossier, le script ci-dessous
crée un dépôt indépendant avec un seul commit. Les branches, les tags et la
configuration distante du dépôt source restent intacts.

Depuis la racine du backend, choisir la branche et le dernier commit à reprendre.
Le script lit uniquement les fichiers du commit courant. Les modifications en
cours, même ajoutées à l'index, et les secrets locaux ignorés restent en dehors
de la copie.

```powershell
# Contrôler la branche et le contenu déjà enregistré avant la préparation.
git status --short --branch
git log -1 --oneline

# Choisir un dossier voisin qui n'existe pas encore. Aucune connexion à GitHub.
.\.venv\Scripts\python.exe scripts/prepare_public.py ..\nouvel-instantane-api

# La copie doit avoir une seule branche main, un seul commit et aucun dépôt distant.
git -C ..\nouvel-instantane-api for-each-ref --format="%(refname)"
git -C ..\nouvel-instantane-api rev-list --all --count
git -C ..\nouvel-instantane-api remote
```

Le script reprend les fichiers et leurs modes Git sans importer les anciens
commits. Il refuse notamment les adresses des auteurs et des créateurs de tags
privés recopiées dans le contenu, les clés privées aux extensions courantes,
les fichiers `.env` et le dossier `.secrets`. L'exemple `.env.example` est conservé.
Si un fichier suivi correspond aux règles du `.gitignore` du commit, le script
refuse de créer la copie, même si ce fichier a été ajouté avec `git add -f`.
Ces vérifications ciblées complètent la recherche de secrets et la relecture du
contenu. Elles portent sur l’instantané. Vérifier séparément l’historique de
chaque branche et les tags avant de publier le dépôt d’origine.
