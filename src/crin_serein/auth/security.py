"""Regrouper les primitives cryptographiques et la politique des mots de passe.

Les mots de passe, choisis par des personnes, sont protégés par Argon2id, qui rend
chaque essai coûteux. Les sessions et liens utilisent des secrets aléatoires de
256 bits : une empreinte SHA-256 suffit à les retrouver sans conserver leur valeur
utilisable en base. Ce module ne décide ni des droits d'accès ni des transactions.

La normalisation NFC précède la validation et la comparaison des mots de passe, pour
traiter de la même façon les écritures Unicode équivalentes. Le budget partagé de calcul
s'applique aussi au hachage : une saturation doit refuser sans immobiliser tous les
traitements.
"""

import hashlib
import re
import secrets
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import BoundedSemaphore, local

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import HTTPException

# Argon2id produit lui-même un sel différent pour chaque empreinte. memory_cost est
# exprimé en Kio : 65536 représente 64 Mio ; time_cost définit trois passages.
# Ces paramètres sont explicites pour permettre leur mesure et leur évolution sur
# l'hébergement choisi. La connexion sait rehacher une ancienne empreinte valide.
password_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1)
# Hachages et vérifications partagent une seule place par processus. Un refus
# immédiat borne la mémoire Argon2 sans immobiliser les threads dans une file.
_password_slot = BoundedSemaphore(1)
_password_reservation = local()
# Une adresse inconnue doit aussi déclencher une vérification Argon2. Cette empreinte
# fictive est créée une fois par processus, sans identité ni mot de passe prédéfini.
dummy_password_hash = password_hasher.hash(secrets.token_urlsafe(32))
# token_urlsafe(32) produit exactement 43 caractères sans remplissage « = ».
# Vérifier ce format évite de rechercher des valeurs arbitraires ou très longues.
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43}$")
# Premier filtre local des valeurs courantes assez longues pour passer le contrat.
# Cette courte liste ne représente pas un catalogue exhaustif de mots compromis ;
# elle reste complétée par les refus de répétition, du nom du produit et de l'email.
COMMON_PASSWORDS = frozenset(
    {
        "passwordpassword",
        "password123456789",
        "123456789012345",
        "1234567890123456",
        "qwertyuiopasdfgh",
        "azertyuiopqsdfgh",
        "motdepassemotdepasse",
        "iloveyouiloveyou",
        "letmeinletmeinletmein",
        "aaaaaaaaaaaaaaa",
        "000000000000000",
        "crinsereincrinserein",
    }
)


def now_utc() -> datetime:
    """Retourner un instant UTC avec fuseau, commun aux contrôles d'expiration.

    Les tests remplacent cette fonction pour avancer l'horloge sans attendre des
    heures. Une même opération conserve ensuite cet instant pour ses comparaisons,
    afin d'éviter des décisions différentes autour d'une limite d'expiration.
    """
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    """Rendre comparables les dates reçues des deux moteurs de base.

    PostgreSQL conserve le fuseau avec timestamptz. SQLite, utilisé uniquement pour
    les tests HTTP isolés, peut restituer une date sans fuseau : elle représente
    ici un instant écrit en UTC. Une date déjà zonée est convertie au même fuseau.
    """
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def new_token() -> str:
    """Créer un secret indépendant avec le générateur cryptographique du système.

    Les 32 octets représentent 256 bits d'entropie. L'encodage compatible avec les
    URL convient aussi aux cookies et aux en-têtes ; il n'encode aucun identifiant
    de compte et ne permet pas de déduire les autres secrets.
    """
    return secrets.token_urlsafe(32)


def token_digest(value: str) -> str:
    """Calculer l'empreinte de recherche d'un secret aléatoire de session ou de lien.

    La base conserve ces 64 caractères hexadécimaux, tandis que le navigateur ou
    l'email reçoit le secret original. Ce hachage rapide convient à son entropie
    élevée ; les mots de passe passent exclusivement par Argon2id.
    """
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_password(value: str) -> str:
    """Normaliser les représentations Unicode équivalentes avant toute empreinte.

    NFC permet notamment de traiter de la même façon un accent composé ou séparé.
    Les espaces, la casse et tous les caractères saisis restent significatifs :
    aucune suppression, conversion en minuscules ou troncature n'est effectuée.
    """
    return unicodedata.normalize("NFC", value)


def validate_new_password(value: str, email: str | None = None) -> str:
    """Valider puis retourner la valeur NFC à enregistrer avec Argon2id.

    La longueur porte sur les caractères Unicode après normalisation. Le filtre
    refuse les valeurs courantes, très répétitives ou liées au produit. Lorsque
    l'email est connu, il refuse aussi son inclusion dans le mot de passe.
    Une ValueError interrompt la validation ou la transaction appelante ; le
    texte d'erreur ne contient jamais la saisie. Aucune composition majuscule /
    chiffre / symbole n'est imposée, afin d'autoriser les phrases de passe.
    """
    value = normalize_password(value)
    folded = value.casefold()
    if not 15 <= len(value) <= 128:
        raise ValueError("Le mot de passe doit contenir entre 15 et 128 caractères")
    if (
        folded in COMMON_PASSWORDS
        or len(set(folded)) < 4
        or "crinserein" in folded.replace(" ", "")
    ):
        raise ValueError("Choisir un mot de passe moins courant")
    if email and email.casefold() in folded:
        raise ValueError("Le mot de passe ne doit pas contenir l'adresse email")
    return value


@contextmanager
def password_processing() -> Iterator[None]:
    """Réserver Argon2 dans un traitement synchrone, avec réentrée du même thread.

    La connexion réserve avant une lecture sans verrou du compte, afin qu'un refus
    ne distingue pas une adresse existante d'une adresse inconnue. Elle libère la
    place avant ses écritures SQL. Ses calculs imbriqués réutilisent la réservation.
    """
    if getattr(_password_reservation, "active", False):
        yield
        return
    if not _password_slot.acquire(blocking=False):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "password_processing_busy",
                "message": (
                    "La vérification des mots de passe est occupée. Réessayez dans un instant."
                ),
            },
            headers={"Retry-After": "1"},
        )
    _password_reservation.active = True
    try:
        yield
    finally:
        _password_reservation.active = False
        _password_slot.release()


def hash_password(value: str) -> str:
    """Protéger aussi créations, changements, rehachages et restauration de la démo."""
    with password_processing():
        return password_hasher.hash(normalize_password(value))


def verify_password(value: str, encoded: str) -> bool:
    """Comparer une saisie normalisée à une empreinte encodée sans propager son erreur.

    L'appelant fournit l'empreinte du compte ou l'empreinte fictive lorsque l'email
    est absent. Une saisie incorrecte et une empreinte illisible retournent False :
    aucune différence interne n'est révélée dans la réponse publique de connexion.
    """
    with password_processing():
        try:
            return password_hasher.verify(encoded, normalize_password(value))
        except (VerificationError, InvalidHashError):
            return False
