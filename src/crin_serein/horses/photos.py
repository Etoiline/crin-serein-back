"""Valider les photos du carnet et ne conserver que leurs pixels réencodés.

La limite porte sur le fichier décodé et sur ses dimensions avant chargement.
L'orientation EXIF est appliquée, puis les métadonnées sont retirées. Aucun nom
de fichier, chemin fourni par le client ou contenu SVG n'entre en stockage.

Les limites d'octets, de pixels et de concurrence protègent des ressources différentes.
Le résultat WebP normalisé est stocké avec la fiche ; une conversion réussie ne
constitue pas encore une sauvegarde tant que la transaction n'est pas confirmée.
"""

import base64
import binascii
import io
import warnings
from collections.abc import Callable
from threading import BoundedSemaphore
from uuid import UUID
from zipfile import ZipFile

from fastapi import HTTPException
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session

from crin_serein.horses.models import Horse

MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_PHOTO_PIXELS = 20_000_000
MAX_PHOTO_ENCODED = 4 * ((MAX_PHOTO_BYTES + 2) // 3)
PHOTO_SIZE = 960
PHOTO_PREFIXES = {
    "data:image/jpeg;base64": "JPEG",
    "data:image/png;base64": "PNG",
    "data:image/webp;base64": "WEBP",
}
# Une conversion par processus borne les images décodées simultanément. Un refus
# immédiat évite que des threads HTTP attendent tous une place dans une file.
_processing_slot = BoundedSemaphore(1)


def process_photo(value: str | None) -> bytes | None:
    """Convertir dans le thread de la route, avec une capacité partagée et un refus public."""
    if value is None:
        return None
    if not _processing_slot.acquire(blocking=False):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "photo_processing_busy",
                "message": "Le traitement des photos est occupé. Réessayez dans un instant.",
            },
            headers={"Retry-After": "1"},
        )
    try:
        return normalize_photo(value)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "validation_error",
                "message": "Vérifiez les informations saisies dans le formulaire.",
                "fields": ["photo"],
            },
        ) from None
    finally:
        _processing_slot.release()


def normalize_photo(value: object) -> bytes | None:
    """Accepter JPEG, PNG et WebP jusqu'à 5 Mio, puis produire un WebP privé borné."""
    if value is None:
        return None
    message = "Choisissez une image JPEG, PNG ou WebP valide de 5 Mo maximum."
    if not isinstance(value, str) or len(value) > MAX_PHOTO_ENCODED + 32:
        raise ValueError(message)
    prefix, separator, encoded = value.partition(",")
    if not separator or prefix not in PHOTO_PREFIXES or len(encoded) > MAX_PHOTO_ENCODED:
        raise ValueError(message)
    try:
        content = base64.b64decode(encoded, validate=True)
        if not content or len(content) > MAX_PHOTO_BYTES:
            raise ValueError(message)
        # Transformer l'avertissement Pillow en refus sans changer ses réglages globaux.
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content), formats=("JPEG", "PNG", "WEBP")) as source:
                if source.format != PHOTO_PREFIXES[prefix]:
                    raise ValueError(message)
                if source.width * source.height > MAX_PHOTO_PIXELS:
                    raise ValueError("La photo ne doit pas dépasser 20 millions de pixels.")
                source.load()
                image = ImageOps.exif_transpose(source)
                image.thumbnail((PHOTO_SIZE, PHOTO_SIZE), Image.Resampling.LANCZOS)
                # Une nouvelle image coupe aussi les profils et informations annexes
                # que certains plugins conservent lors d'une simple conversion.
                alpha = "A" in image.getbands() or "transparency" in image.info
                pixels = image.convert("RGBA" if alpha else "RGB")
                clean = Image.new(pixels.mode, pixels.size)
                clean.paste(pixels)
                output = io.BytesIO()
                clean.save(output, format="WEBP", quality=82, method=4)
                return output.getvalue()
    except (
        binascii.Error,
        OSError,
        SyntaxError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as error:
        raise ValueError(message) from error


def add_photos_to_export(
    archive: ZipFile,
    database: Session,
    owner_id: UUID,
    *,
    before_read: Callable[[], None] | None = None,
    on_photo: Callable[[int], None] | None = None,
) -> None:
    """Lire une photo à la fois et vérifier les budgets avant de l'ajouter au ZIP.

    Les callbacks laissent l'export appliquer ses limites sans coupler le module
    de photos à son stockage temporaire ou à ses erreurs métier.
    """
    if before_read is not None:
        before_read()
    with database.execute(
        select(Horse.id, Horse.photo_data)
        .where(Horse.owner_id == owner_id, Horse.photo_version.is_not(None))
        .order_by(Horse.id)
        .execution_options(yield_per=1)
    ) as photos:
        rows = iter(photos)
        while True:
            if before_read is not None:
                before_read()
            row = next(rows, None)
            if row is None:
                break
            horse_id, content = row
            if content is not None:
                if on_photo is not None:
                    on_photo(len(content))
                archive.writestr(f"photos/{horse_id}.webp", content)
