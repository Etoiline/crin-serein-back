"""Brancher Alembic sur les modèles et le compte SQL réservé aux migrations.

Le même moteur applique les exigences TLS que l'API, mais Compose lui fournit
un rôle autorisé à modifier le schéma. La table de suivi des révisions reste dans
le schéma migrations, séparé de public et inaccessible au rôle applicatif.

Les imports de modèles alimentent Base.metadata pour la comparaison du schéma, sans
exécuter create_all. Les modes en ligne et hors ligne utilisent le contexte Alembic ;
les valeurs de connexion proviennent de Settings plutôt que d'une URL secrète dans
alembic.ini.
"""

from logging.config import fileConfig

from alembic import context

# Cet import déclare les tables des modèles dans Base.metadata. Sans lui, alembic
# check ou autogenerate pourrait croire que les tables existantes n'ont plus de
# modèle. F401 est ignoré car l'effet de déclaration est l'intention de l'import.
from crin_serein.auth import models as auth_models  # noqa: F401
from crin_serein.care import models as care_models  # noqa: F401
from crin_serein.core.config import get_settings
from crin_serein.db.base import Base
from crin_serein.db.session import create_database_engine
from crin_serein.demo import models as demo_models  # noqa: F401
from crin_serein.horses import models as horse_models  # noqa: F401
from crin_serein.reminders import models as reminder_models  # noqa: F401
from crin_serein.terms import models as terms_models  # noqa: F401

configuration = context.config
if configuration.config_file_name is not None:
    fileConfig(configuration.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Produire le SQL d'une migration sans ouvrir de connexion à PostgreSQL.

    Les valeurs littérales sont écrites dans le script SQL ; le dialecte et les
    métadonnées gardent la génération cohérente avec le mode connecté.
    """
    context.configure(
        url=get_settings().database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        version_table_schema="migrations",
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Exécuter les révisions dans une transaction avec le moteur dédié.

    compare_type inclut les différences de types lors des vérifications de schéma.
    Le contexte transactionnel coordonne l'exécution et le suivi de version ; le
    finally libère le pool même si une migration ou une comparaison échoue.
    """
    engine = create_database_engine(get_settings())
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
                # L'API ne reçoit aucun droit sur ce schéma réservé au déploiement.
                version_table_schema="migrations",
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
