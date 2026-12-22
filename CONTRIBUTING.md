# Contribuer à l’API Crin Serein

[Accueil](README.md) · [Développement](docs/developpement.md) · [Sécurité](SECURITY.md)

**Vous soupçonnez une faille ?** Suivez la [procédure de signalement privé](SECURITY.md)
avant de publier une issue, du code ou une capture. Gardez les détails dans le rapport privé.

## Signaler un bug ou proposer une évolution

Cherchez d’abord dans les issues ouvertes et fermées. Si le bug est nouveau, ouvrez
**Issues → New issue → Signaler un bug de l’API**. Décrivez le cas le plus court
avec des données fictives, le résultat attendu et le résultat obtenu. Indiquez si
possible la méthode, la route anonymisée et le statut HTTP.
Pour une évolution importante, présenter le besoin dans une issue permet de discuter
du périmètre avant d’écrire le code.

## Préparer une branche

Créez un fork sur GitHub, clonez **votre fork** puis ouvrez un terminal à sa racine.
Dans ce nouveau clone, `origin` désigne votre fork. Remplacez `URL_SOURCE` par l’adresse
de clonage du dépôt d’origine, disponible sous **Code**. Adaptez le nom de la branche.

```sh
# Ajouter le dépôt d’origine une seule fois dans ce clone.
git remote add upstream URL_SOURCE
# Récupérer dev même si le fork ne contient que main.
git fetch --no-tags upstream dev
# Partir de la dernière version de dev sans suivre la branche du dépôt d’origine.
git switch --no-track -c fix/pagination-chevaux upstream/dev
```

Avant le premier commit, vérifiez l’identité associée à ce clone avec
`git config user.name` et `git config user.email`. Pour garder votre adresse privée,
copiez l’adresse `noreply` fournie dans les paramètres email de GitHub et configurez-la
avec `git config --local user.email "ADRESSE_NOREPLY"` en remplaçant le paramètre.

## Développer et tester l’API

Depuis la racine du dépôt, utilisez Git, Python 3.13 et Poetry 2.5.1 installé en dehors
de l’environnement du projet. Si vous préférez Docker, suivez le
[démarrage rapide](README.md#démarrage-rapide) puis les [tests du conteneur](README.md#tests).

```sh
# Utiliser un environnement dédié. La synchronisation peut retirer des paquets
# absents du verrou si un environnement partagé est déjà actif.
poetry env use 3.13
poetry check --lock
poetry sync --with dev --no-root

# Exemple de test ciblé sur les fiches chevaux, sans serveur PostgreSQL.
poetry run python -m pytest -m "not postgres" tests/test_horses.py

# Vérifier ensuite les interactions avec les autres domaines, le style et les types.
poetry run python -m pytest -m "not postgres" --strict-markers
poetry run ruff check src tests scripts alembic
poetry run ruff format --check src tests scripts alembic
poetry run mypy
```

Les tests HTTP créent une base SQLite éphémère et simulent les emails. Si votre terminal
définit déjà `EMAIL_MODE`, utilisez `disabled` pour ces tests. Aucun compte réel n’est requis.

- Placez les routes dans [api](src/crin_serein/api) et les règles métier dans le
  [domaine concerné](docs/developpement.md#organisation-du-code). Pour une correction,
  ajoutez un cas qui reproduit le problème dans [tests](tests).
- Préservez les droits du propriétaire, la protection CSRF et la révision lue avant
  une écriture. Si le contrat change, vérifiez les statuts HTTP, y compris les conflits
  `409` concernés, et actualisez le [guide de l’API](docs/api.md).
- Pour un changement de schéma, ajoutez une [migration Alembic](alembic/versions).
  Pour vérifier les migrations sur base vide et peuplée ou tester la concurrence,
  lancez `python scripts/verify_ci.py` depuis l’hôte avec Git, Python 3.13 et Docker
  Compose 2.24.4 ou plus récent en mode conteneurs Linux. Utilisez cette
  [pile PostgreSQL jetable](docs/developpement.md#migrations-et-intégration-continue)
  pour les essais de retour arrière.
- Documentez en français le rôle des fichiers et les choix non évidents, notamment
  les limites de transaction. Si les dépendances changent, utilisez Poetry pour mettre
  à jour [le verrou](poetry.lock) et consultez les [contrôles de la CI](README.md#tests).

Seul le [parcours de bout en bout](docs/developpement.md#tests-de-bout-en-bout)
nécessite aussi un clone du web. Il est utile pour vérifier un changement partagé.

## Ouvrir une pull request

1. Relisez `git diff --cached` et lancez `git diff --cached --check` avant chaque commit.
   Écartez les secrets, les fichiers locaux et les données personnelles, y compris dans
   les captures et les journaux. Utilisez un message court en anglais précédé d’un
   Gitmoji, par exemple `🐛 Preserve horse filters across pages`.
2. Vérifiez que `git remote get-url origin` désigne votre fork puis publiez votre branche
   avec `git push -u origin HEAD`. Sur GitHub, choisissez le dépôt d’origine et
   **`dev` comme branche de base**. `main` sert aux versions déployées et `demo` à la démonstration.
3. Décrivez un seul changement, liez l’issue éventuelle et indiquez les commandes
   exécutées, leurs résultats et les contrôles restant à faire. Si le web évolue aussi,
   liez les deux pull requests et précisez l’ordre d’intégration.

Laissez la version et les tags à l’équipe qui prépare la release. L’entrée du
changelog est rédigée en anglais lors de la validation du changement.
