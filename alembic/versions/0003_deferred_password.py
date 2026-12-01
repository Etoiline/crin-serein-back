"""Permettre un compte en attente sans mot de passe avant le lien de confirmation.

Cette évolution conserve les comptes et empreintes existants. Seuls les nouveaux
comptes en attente peuvent avoir password_hash=NULL ; une contrainte garantit
qu'un compte vérifié possède toujours une empreinte. Le choix du mot de passe et
la vérification sont confirmés ensemble dans la transaction du parcours email.

La valeur nulle représente uniquement l'attente de confirmation, et non un mot de passe
vide ou un moyen de connexion alternatif. Le retour de migration doit tenir compte de
ces lignes avant de restaurer une colonne obligatoire.
"""

import sqlalchemy as sa
from alembic import context, op

revision: str = "0003_deferred_password"
down_revision: str | None = "0002_authentication"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Autoriser l'absence d'empreinte tout en protégeant les comptes déjà vérifiés.

    Aucune empreinte n'est supprimée ou recalculée. Les inscriptions antérieures
    encore en attente fonctionnent avec leurs liens habituels ; leur confirmation
    choisira la valeur finale. La contrainte s'applique aussi aux écritures SQL
    réalisées indépendamment de la validation de l'API.
    """
    op.alter_column("users", "password_hash", existing_type=sa.String(255), nullable=True)
    op.create_check_constraint(
        "ck_users_verified_password",
        "users",
        "email_verified_at IS NULL OR password_hash IS NOT NULL",
    )


def downgrade() -> None:
    """Rétablir l'ancien contrat seulement si toutes les empreintes sont présentes.

    Le premier schéma exigeait une empreinte dès l'inscription. Lorsque de nouveaux
    comptes attendent encore leur choix, ce retour est refusé avant toute modification :
    aucun mot de passe fictif n'est inventé et aucun compte n'est supprimé pour rendre
    le schéma compatible. Les aller-retour CI sont exécutés sur une pile neuve vide.
    """
    # La vérification exige les données réelles ; un script SQL hors connexion
    # ne permettrait pas de décider si le retour protège les comptes en attente.
    if context.is_offline_mode():
        raise RuntimeError("Le retour à l'ancien schéma exige une connexion à la base.")
    missing = (
        op.get_bind()
        .execute(sa.text("SELECT count(*) FROM users WHERE password_hash IS NULL"))
        .scalar_one()
    )
    if missing:
        raise RuntimeError(
            "Retour au schéma précédent refusé : des comptes attendent leur mot de passe."
        )
    op.drop_constraint("ck_users_verified_password", "users", type_="check")
    op.alter_column("users", "password_hash", existing_type=sa.String(255), nullable=False)
