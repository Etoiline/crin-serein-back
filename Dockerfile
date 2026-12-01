# L'image runtime contient le socle API ; development ajoute les outils et les tests locaux.
#
# Les cibles explicites séparent le serveur, les outils de développement et l'entrée
# Railway. Compose choisit sa cible par service ; la dernière étape fournit le démarrage
# de production avec préparation des certificats et environnement HTTP limité.
FROM python:3.13-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=true \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

ARG POETRY_VERSION=2.5.1
RUN python -m pip install --no-cache-dir "poetry==${POETRY_VERSION}"

# Installer depuis le verrou avant de copier le code conserve le cache des dépendances.
COPY pyproject.toml poetry.lock ./
RUN poetry install --only main --no-root --no-ansi

COPY src ./src
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini
COPY scripts ./scripts

# Le serveur fonctionne avec un utilisateur dédié plutôt qu'avec les droits root.
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --home-dir /app --no-create-home app \
    && chown -R app:app /app

USER app

EXPOSE 8000

# Le service migrations applique le schéma ; borner aussi les connexions HTTP simultanées.
CMD ["uvicorn", "crin_serein.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--limit-concurrency", "64"]

FROM runtime AS development

# Les dépendances de vérification sont installées dans le même environnement virtuel isolé.
USER root
RUN poetry install --with dev --no-root --no-ansi \
    && chown -R app:app /app
COPY --chown=app:app tests ./tests
USER app

# Railway sélectionne cette dernière étape ; Compose conserve ses cibles explicites.
FROM runtime AS production
CMD ["python", "scripts/railway.py", "serve"]
