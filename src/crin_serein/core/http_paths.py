"""Classer les chemins HTTP utilisés par la confidentialité et les erreurs publiques.

Ces fonctions ne donnent aucun droit d'accès : elles choisissent les protections
de réponse et les champs d'erreur autorisés. Les routeurs et dépendances restent
responsables de l'identification, de la propriété et du rôle.
"""


def is_private_path(path: str) -> bool:
    """Interdire le cache des réponses privées, y compris des listes administratives."""
    return path.startswith(
        (
            "/auth/",
            "/admin/",
            "/terms/",
            "/horses",
            "/care-types",
            "/care-events",
            "/care-reminders",
        )
    )


def is_care_path(path: str) -> bool:
    """Reconnaître les champs des soins sans confondre leur préfixe avec une fiche cheval."""
    parts = path.strip("/").split("/")
    return parts[0] in ("care-types", "care-events") or (
        len(parts) >= 3 and parts[0] == "horses" and parts[2] == "care-events"
    )


def is_reminder_path(path: str) -> bool:
    """Identifier les contrats de rappel indépendamment des champs de fiche cheval."""
    parts = path.strip("/").split("/")
    return parts[0] == "care-reminders" or (
        len(parts) >= 3 and parts[0] == "horses" and parts[2] == "care-reminders"
    )
