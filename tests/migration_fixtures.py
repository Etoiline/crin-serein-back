"""Décrire le contenu fictif du schéma 0016 avant les révisions d'édition.

Les champs sont volontairement déclarés ici selon le schéma historique, sans
import des modèles ORM actuels. Les identifiants, dates et valeurs sont déterministes
pour retrouver exactement le même jeu lors des contrôles dans plusieurs conteneurs.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid5

type Row = dict[str, object]
type FixtureRows = dict[str, list[Row]]

# Le catalogue vient de la migration 0006 et sert de référence aux soins et rappels.
CARE_TYPES = (
    ("marechal", "Maréchal"),
    ("vaccin", "Vaccin"),
    ("dentiste", "Dentiste"),
    ("osteo", "Ostéo"),
    ("vermifuge", "Vermifuge"),
    ("veterinaire", "Vétérinaire"),
    ("cure", "Cure"),
    ("autre", "Autre"),
)

# Une image WebP synthétique de deux pixels de côté, indépendante du code de conversion actuel.
PHOTO_DATA = bytes.fromhex(
    "524946461e000000574542505650384c110000002f0140000007d0acc634a9ff8188e87f0000"
)


def care_type_id(code: str) -> UUID:
    """Retrouver l'identifiant figé dans la migration historique du catalogue."""
    return uuid5(NAMESPACE_URL, f"crin-serein:care-types:{code}")


def catalog_rows() -> list[Row]:
    """Décrire les références déjà présentes dans la base avant la création des témoins."""
    return [{"id": care_type_id(code), "code": code, "label": label} for code, label in CARE_TYPES]


def fixture_rows(namespace: UUID) -> FixtureRows:
    """Préparer des comptes et des données liées couvrant les valeurs facultatives et exactes."""

    def identifier(name: str) -> UUID:
        return uuid5(namespace, name)

    def digest(name: str) -> str:
        return sha256(f"{namespace}:{name}".encode()).hexdigest()

    primary = identifier("primary-user")
    secondary = identifier("secondary-user")
    pending = identifier("pending-user")
    primary_email = f"migration-primary-{namespace.hex}@example.com"
    secondary_email = f"migration-secondary-{namespace.hex}@example.com"
    stallion = identifier("stallion")
    mare = identifier("mare")
    other_horse = identifier("other-horse")
    terms = identifier("terms")

    created = datetime(2024, 3, 1, 8, 15, 12, 123456, tzinfo=UTC)
    updated = created + timedelta(days=4, microseconds=1)
    timestamps: Row = {"created_at": created, "updated_at": updated}
    vaccine = care_type_id("vaccin")
    farrier = care_type_id("marechal")
    treatment = care_type_id("cure")

    def user_row(account: UUID, email: str, name: str | None, *, verified: bool, role: str) -> Row:
        return {
            "id": account,
            "email": email,
            "display_name": name,
            # Cette empreinte fictive sert uniquement à contrôler la conservation de la colonne.
            "password_hash": digest(str(account)) if verified else None,
            "email_verified_at": created if verified else None,
            "is_active": True,
            "created_at": created,
            "role": role,
            "deletion_requested_at": None,
            "deletion_scheduled_at": None,
            "deletion_notice_sent_at": None,
            "deletion_reminder_sent_at": None,
            "deletion_retry_at": None,
        }

    def session_row(
        name: str, owner: UUID | None, *, remember: bool = False, revoked: bool = False
    ) -> Row:
        if owner is None:
            idle, duration = 1200, timedelta(minutes=20)
        elif remember:
            idle, duration = 604800, timedelta(days=30)
        else:
            idle, duration = 3600, timedelta(hours=12)
        return {
            "id": identifier(name),
            "user_id": owner,
            "token_hash": digest(name),
            "csrf_token": digest(f"csrf:{name}")[:43],
            "remember_me": remember,
            "idle_seconds": idle,
            "created_at": created,
            "last_seen_at": created + timedelta(minutes=5),
            "expires_at": created + duration,
            "revoked_at": created + timedelta(minutes=6) if revoked else None,
        }

    def token_row(name: str, owner: UUID, purpose: str, *, used: bool) -> Row:
        return {
            "id": identifier(name),
            "user_id": owner,
            "purpose": purpose,
            "token_hash": digest(name),
            "created_at": created,
            "expires_at": created
            + (timedelta(days=1) if purpose == "verify_email" else timedelta(minutes=30)),
            "used_at": created + timedelta(minutes=2) if used else None,
        }

    horse_defaults: Row = {
        "birth_date": None,
        "birth_year": None,
        "sex": None,
        "breed": None,
        "notes": None,
        "photo_data": None,
        "photo_version": None,
        **timestamps,
    }
    care_defaults: Row = {
        "professional": None,
        "product": None,
        "notes": None,
        "end_date": None,
        "price": None,
        **timestamps,
    }
    reminder_defaults: Row = {
        "automatic": False,
        "due_date": date(2024, 8, 31),
        "frequency_interval": None,
        "frequency_unit": None,
        **timestamps,
    }

    # L'ordre suit les dépendances SQL pour insérer comptes et référentiels avant leurs enfants.
    return {
        "users": [
            user_row(primary, primary_email, "Élise", verified=True, role="user"),
            user_row(secondary, secondary_email, "Autre responsable", verified=True, role="admin"),
            user_row(
                pending,
                f"migration-pending-{namespace.hex}@example.com",
                None,
                verified=False,
                role="user",
            ),
        ],
        "terms_versions": [
            {
                "id": terms,
                "version": f"fixture-{namespace.hex}",
                "content": "CGU fictives du scénario de migration.",
                "change_summary": "Publication fictive.",
                "requires_acceptance": True,
                "revision": 1,
                "published_at": created,
                "publication_number": 1,
                "created_at": created,
                "updated_at": created,
            }
        ],
        "terms_acceptances": [
            {
                "id": identifier(f"acceptance-{owner}"),
                "user_id": owner,
                "terms_version_id": terms,
                "accepted_at": created + timedelta(minutes=1),
                "channel": "web",
                "context": "registration",
            }
            for owner in (primary, secondary)
        ],
        "auth_sessions": [
            session_row("active-session", primary),
            session_row("revoked-session", secondary, remember=True, revoked=True),
            session_row("anonymous-session", None),
        ],
        "account_tokens": [
            token_row("verification-token", pending, "verify_email", used=False),
            token_row("reset-token", primary, "reset_password", used=True),
        ],
        "email_change_requests": [
            {
                "id": identifier("email-change"),
                "user_id": primary,
                "old_email": primary_email,
                "new_email": f"migration-new-{namespace.hex}@example.com",
                "old_token_hash": digest("email-change-old"),
                "new_token_hash": digest("email-change-new"),
                "created_at": created,
                "expires_at": created + timedelta(minutes=30),
                "old_confirmed_at": created + timedelta(minutes=3),
                "new_confirmed_at": None,
                "completed_at": None,
                "cancelled_at": None,
            }
        ],
        "horses": [
            horse_defaults
            | {
                "id": stallion,
                "owner_id": primary,
                "name": "Éclair",
                "birth_date": date(2016, 2, 29),
                "sex": "stallion",
                "breed": "Selle français",
                "notes": "Calme à l'écurie.\nVigilance en extérieur.",
                "photo_data": PHOTO_DATA,
                "photo_version": identifier("photo"),
            },
            horse_defaults
            | {
                "id": mare,
                "owner_id": primary,
                "name": "Aurore",
                "birth_year": 2019,
                "sex": "mare",
            },
            horse_defaults | {"id": other_horse, "owner_id": secondary, "name": "Serein"},
        ],
        "care_events": [
            care_defaults
            | {
                "id": identifier("paid-care"),
                "horse_id": stallion,
                "care_type_id": vaccine,
                "care_date": date(2024, 2, 29),
                "professional": "Camille",
                "product": "Vaccin fictif",
                "notes": "Contrôle effectué.",
                "price": Decimal("85.57"),
            },
            care_defaults
            | {
                "id": identifier("undetermined-price"),
                "horse_id": mare,
                "care_type_id": treatment,
                "care_date": date(2024, 3, 1),
                "end_date": date(2024, 3, 15),
            },
            care_defaults
            | {
                "id": identifier("free-care"),
                "horse_id": other_horse,
                "care_type_id": farrier,
                "care_date": date(2024, 3, 2),
                "price": Decimal("0.00"),
            },
        ],
        "care_reminders": [
            reminder_defaults
            | {
                "id": identifier("vaccine-exception"),
                "horse_id": stallion,
                "care_type_id": vaccine,
                "automatic": True,
                "due_date": None,
                "frequency_interval": 6,
                "frequency_unit": "months",
            },
            reminder_defaults
            | {
                "id": identifier("manual-reminder"),
                "horse_id": stallion,
                "care_type_id": vaccine,
            },
            reminder_defaults
            | {
                "id": identifier("other-automatic-reminder"),
                "horse_id": other_horse,
                "care_type_id": farrier,
                "automatic": True,
                "due_date": None,
                "frequency_interval": 1,
                "frequency_unit": "years",
            },
        ],
        "general_care_reminders": [
            {
                "id": identifier(f"general-{owner}"),
                "owner_id": owner,
                "care_type_id": vaccine,
                "frequency_interval": frequency,
                "frequency_unit": "years",
                **timestamps,
            }
            for owner, frequency in ((primary, 1), (secondary, 2))
        ],
    }
