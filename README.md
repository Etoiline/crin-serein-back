# Crin Serein · API

Crin Serein est un carnet de suivi pour les propriétaires de chevaux. L’API conserve les fiches,
les soins et leur coût. Elle calcule aussi les prochaines échéances à partir des soins réalisés.

**Version de l'API** `0.5.2` · Python 3.13 · FastAPI · PostgreSQL 18 · [Dépendances](pyproject.toml) · [Historique](CHANGELOG.md)

[Démarrage rapide](#démarrage-rapide) · [Premier compte](#premier-compte) · [Fonctionnalités](#fonctionnalités) · [Architecture](#architecture) · [Tests](#tests) · [Contribuer](CONTRIBUTING.md)

Pour [signaler une vulnérabilité en privé](SECURITY.md), gardez les détails hors des issues et des pull requests.

<!-- Capture locale de /docs. Après une évolution du contrat OpenAPI, vérifier le
     titre, la version et les routes visibles. Ne pas capturer de requête authentifiée. -->
![Swagger UI affiche les routes de session, de disponibilité des inscriptions et de demande de lien](docs/images/api.png)

## Démarrage rapide

Installer Docker avec les conteneurs Linux et Docker Compose **2.24.4 ou plus récent**.
Depuis la racine de ce dépôt, ces commandes suffisent pour essayer l’API sans interface web
ni installation de Python sur la machine.

Sous Linux, cloner le dépôt avec le compte qui lancera Compose. `init-local`
reprend automatiquement le propriétaire du dossier. Avec un accès au moteur Docker,
aucun `sudo` ni réglage manuel des [permissions des secrets](docs/exploitation.md#permissions-sous-linux)
n’est nécessaire sur une copie neuve.

```powershell
# Générer les mots de passe et les certificats dans .secrets/ sur une copie neuve.
# L’outil réécrit .env à partir du modèle et conserve les secrets existants.
docker compose run --build --rm --no-deps init-local

# Attendre PostgreSQL, la préparation des rôles et les migrations avant l’API.
# Mailpit intercepte les messages de test sans les envoyer à de vraies adresses.
docker compose -f compose.yaml -f compose.mail-local.yaml up --build -d --wait

# Vérifier la connexion de l’API à sa base sur le port HTTP publié.
curl.exe http://127.0.0.1:8001/health/ready
```

La réponse attendue est `{"status":"ready","database":"ok"}`. Sous Linux ou macOS,
remplacer `curl.exe` par `curl`. Ouvrir [Swagger UI](http://127.0.0.1:8001/docs)
pour essayer les routes ou télécharger le [schéma OpenAPI](http://127.0.0.1:8001/openapi.json).
[Mailpit](http://127.0.0.1:8026) reçoit les messages locaux. PostgreSQL reste sur le réseau Docker.

## Premier compte

Sur une base neuve hors démo, les inscriptions attendent la publication des conditions
générales d’utilisation (CGU). Un opérateur ayant accès au terminal peut créer le premier
administrateur avant cette publication.

```powershell
# Conserver le terminal interactif pour la saisie masquée du mot de passe.
# La commande refuse un administrateur existant ou une base avec un compte vérifié.
docker compose exec api python -m scripts.bootstrap_admin
```

1. Donner une adresse libre dont on maîtrise la boîte. Confirmer avec `OUI` remplace la vérification
   par email pour ce compte uniquement. Saisir deux fois le mot de passe de 15 à 128 caractères.
2. Pour utiliser l’interface, ouvrir un second terminal à la racine du dépôt **Crin Serein Web**.
   Avec Node.js 26.12.1 et pnpm 12.15.0, lancer `pnpm install --frozen-lockfile` puis `pnpm dev`.
   Ouvrir la [connexion](http://127.0.0.1:5174/connexion).
3. Dans **Administration → CGU**, rédiger, relire et publier une version. Un brouillon garde
   les inscriptions fermées. Chaque utilisateur, y compris l’administrateur, donne son accord.
4. Vérifier [l’état des inscriptions](http://127.0.0.1:8001/auth/registration-status).
   Avec des CGU publiées et le transport email activé, la réponse est `{"status":"open"}`.

Le [guide d’exploitation](docs/exploitation.md) explique les états d’attente, les migrations
sur une base existante, la configuration des emails et l’arrêt de la pile.
Pour tester le build web avec `pnpm preview`, l’API locale accepte aussi les
formulaires sur le port `4174`. Sur une installation existante, vérifier les
[origines autorisées et la destination des liens email](docs/exploitation.md#prévisualisation-du-web).
Pour une instance fictive partagée, suivre le [guide Railway](docs/exploitation.md#démonstration-railway).

## Fonctionnalités

| Besoin | Route à explorer | Comportement |
| --- | --- | --- |
| Retrouver un cheval | `GET /horses` | Recherche et photos limitées au carnet du responsable. |
| Consulter les soins | `GET /care-events` | Historique filtrable par cheval, type et période. |
| Suivre le budget | `GET /care-events/expenses?year=2026` | Douze totaux mensuels calculés sur toute la sélection. |
| Prévoir les soins | `GET /care-reminders/calendar?month=2026-06` | Échéances du mois et compteur des règles sans date. |
| Gérer son compte | `GET /auth/me` | Session, rôle et état d’acceptation des CGU. |

Ces lectures nécessitent une session. Le [guide de l’API](docs/api.md) détaille les cookies,
le jeton CSRF, la pagination, les conflits de modification et l’export du carnet.

## Architecture

- [La fabrique FastAPI](src/crin_serein/main.py) assemble les [routes HTTP](src/crin_serein/api),
  les contrôles d’accès et les tâches périodiques.
- Les modules [chevaux](src/crin_serein/horses), [soins](src/crin_serein/care) et
  [rappels](src/crin_serein/reminders) portent les règles du carnet.
- [Authentification](src/crin_serein/auth), [administration](src/crin_serein/admin) et
  [CGU](src/crin_serein/terms) gèrent les comptes et leurs droits.
- [SQLAlchemy](src/crin_serein/db) accède à PostgreSQL avec un rôle applicatif limité.
  [Alembic](alembic/versions) fait évoluer le schéma avec un rôle distinct.

## Tests

```powershell
# Neutraliser Mailpit pour le seul processus de test. Les scénarios qui simulent
# une messagerie absente doivent rester indépendants de la pile en cours.
docker compose exec -e EMAIL_MODE=disabled api python -m pytest -m "not postgres" --strict-markers -q

# Vérifier le style, le formatage et les types, migrations comprises.
docker compose exec api ruff check src tests scripts alembic
docker compose exec api ruff format --check src tests scripts alembic
docker compose exec api mypy
```

Pour tester aussi les migrations, TLS, les permissions et la concurrence, lancer
`python scripts/verify_ci.py` depuis l’hôte avec Python 3.13, Git et Docker.
Le script utilise une pile jetable. La [CI](.github/workflows/ci.yml) teste aussi
les exclusions Docker sur l’hôte, lance [Gitleaks](docs/developpement.md#contrôle-gitleaks)
et refuse toute alerte de [pip-audit](docs/developpement.md#audit-des-dépendances).
Le guide décrit [Dependabot et l’activation des règles de branche](docs/developpement.md#mises-à-jour-et-protection-des-branches).

Avec un clone du frontend à côté de ce dépôt, lancer aussi le
[parcours Playwright](docs/developpement.md#tests-de-bout-en-bout). Remplacer le dernier
argument par le chemin du clone si son nom diffère.

```powershell
# Depuis le backend. Docker construit le site, lance Chromium et retire la base de test.
python scripts/verify_ci.py --e2e ../crin-serein-front
```
