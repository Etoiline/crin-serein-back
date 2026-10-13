"""Chercher chaque mot dans les trois textes d'un soin avant son chargement.

PostgreSQL normalise les accents avec ses fonctions natives, sans extension ni
migration. SQLite utilise le même pliage dans les tests HTTP ; les tests PostgreSQL
exercent séparément la compilation et les fonctions réellement utilisées en production.
"""

from typing import Any
from unicodedata import normalize

from sqlalchemy import Text, and_, or_, true
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.functions import FunctionElement

from crin_serein.care.models import CareEvent

COMBINING_MARKS = "".join(chr(code) for code in range(0x0300, 0x0370))
_SEARCH_TRANSLATION = str.maketrans(
    {**dict.fromkeys(COMBINING_MARKS, None), "œ": "oe", "æ": "ae", "ß": "ss"}
)


def normalize_care_text(value: str | None) -> str:
    """Décomposer les accents latins, plier la casse et traiter les ligatures usuelles."""
    return normalize("NFKD", value or "").lower().translate(_SEARCH_TRANSLATION)


class _CareSearchText(FunctionElement[str]):
    """Représenter le texte plié avec une expression SQL cacheable par dialecte."""

    type = Text()
    inherit_cache = True


@compiles(_CareSearchText, "postgresql")
def _postgres_search_text(element: _CareSearchText, compiler: SQLCompiler, **kwargs: Any) -> str:
    """Employer uniquement les fonctions natives disponibles dans PostgreSQL UTF-8."""
    source = compiler.process(element.clauses, **kwargs)
    marks = compiler.render_literal_value(COMBINING_MARKS, Text())
    return (
        "replace(replace(replace("
        f"translate(lower(normalize(coalesce({source}, ''), NFKD)), {marks}, ''), "
        "'œ', 'oe'), 'æ', 'ae'), 'ß', 'ss')"
    )


@compiles(_CareSearchText, "sqlite")
def _sqlite_search_text(element: _CareSearchText, compiler: SQLCompiler, **kwargs: Any) -> str:
    """Appeler la fonction de normalisation enregistrée sur la base éphémère des tests."""
    return f"crin_care_text({compiler.process(element.clauses, **kwargs)})"


def care_search_condition(query: str) -> ColumnElement[bool]:
    """Exiger tous les mots, chacun pouvant apparaître dans un champ différent.

    contains échappe les caractères de LIKE : %, _ et / restent du texte littéral.
    Les valeurs recherchées sont des paramètres liés, jamais du SQL construit à partir
    de la saisie. Le filtre complète toujours le contrôle de propriété de la route.
    """
    words = dict.fromkeys(normalize_care_text(query).split())
    fields = [
        _CareSearchText(CareEvent.notes),
        _CareSearchText(CareEvent.product),
        _CareSearchText(CareEvent.professional),
    ]
    return and_(
        true(),
        *(or_(*(field.contains(word, autoescape=True) for field in fields)) for word in words),
    )
