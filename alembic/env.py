"""Configurer Alembic avec un compte dédié et isoler son suivi des tables métier."""

from logging.config import fileConfig

from alembic import context

from crin_serein.core.config import get_settings
from crin_serein.db.base import Base
from crin_serein.db.session import create_database_engine

configuration = context.config
if configuration.config_file_name is not None:
    fileConfig(configuration.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Produire du SQL sans connexion à PostgreSQL."""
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
    """Appliquer les migrations puis libérer le moteur utilisé par cette commande."""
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
