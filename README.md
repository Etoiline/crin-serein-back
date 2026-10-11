# Crin Serein Back

API FastAPI de Crin Serein, partagée par l'application web et l'application mobile.

Version de l'API : `0.3.0`, déclarée dans `pyproject.toml` et synchronisée avec
`crin_serein.__version__`, utilisé par la documentation OpenAPI.

[Historique des changements](CHANGELOG.md) · [Instructions agent et validation](AGENTS.md)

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
`DELETE /horses/{horse_id}` vérifie la session, l'origine et le CSRF puis confirme
la suppression définitive par un `204` sans corps après le commit.
`0005_horses` ajoute sa table sans modifier les comptes et sessions. Les soins et
rappels seront ajoutés séparément. Le [guide de test](../crin-serein-doc/guides/tester-chevaux.md)
décrit les essais sur PostgreSQL et le navigateur réels.

## Authentification validée

Les comptes utilisent l'email, un mot de passe et un nom d'affichage facultatif.
La connexion attend la vérification de l'email. L'API expose les parcours `/auth` :
inscription, confirmation, connexion, utilisateur courant, déconnexion et récupération.
Les sessions sont révocables en base, avec cookies protégés et contrôle CSRF.
Les mots de passe sont hachés avec Argon2id et les demandes limitées en base.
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

## Vérifications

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

Le workflow [backend](.github/workflows/ci.yml) exécute les tests hors PostgreSQL, Ruff
et Mypy sur chaque push et pull request, avec Python 3.13 et Poetry 2.5.1.
Un second job construit les images Docker et teste Alembic, les permissions PostgreSQL,
TLS et les parcours d'authentification simultanés dans une pile neuve. Le retour arrière
de la migration est testé seulement dans cette base temporaire, jamais dans les comptes locaux.
Les dépendances restent installées depuis `poetry.lock`.

```powershell
# Reproduire le job Docker dans une copie temporaire, sans utiliser les secrets ou services locaux.
python scripts/verify_ci.py
```

Docker doit utiliser des conteneurs Linux avec Compose 2.24.4 ou supérieur. Le script
retire les ports et montages de sources avec [compose.ci.yaml](compose.ci.yaml), vérifie
l'isolation avant toute création, puis nettoie les seules ressources du projet temporaire.
Le fonctionnement détaillé et les contrôles à confirmer sur GitHub sont décrits dans
le [guide commun](https://github.com/Etoiline/crin-serein-doc/blob/dev/guides/verifications-github-actions.md).

## Dépôts associés

- [Application web](https://github.com/Etoiline/crin-serein-front)
- [Application mobile](https://github.com/Etoiline/crin-serein-mobile)
- [Documentation commune](https://github.com/Etoiline/crin-serein-doc)

Les développements se font sur `dev`. La branche `main` sert de référence stable.
