"""Partager le pliage Unicode des recherches SQL des chevaux et des soins.

PostgreSQL utilise ses fonctions natives sans extension ni migration. SQLite
reçoit la même normalisation dans les bases éphémères des tests HTTP.

La normalisation doit rester cohérente entre les mots demandés et les colonnes
comparées. Ce module définit l'expression SQL partagée ; chaque domaine choisit ensuite
ses champs et combine la recherche avec ses contrôles de propriété.
"""

from typing import Any
from unicodedata import normalize

from sqlalchemy import Text
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.functions import FunctionElement

COMBINING_MARKS = "".join(chr(code) for code in range(0x0300, 0x0370))
_TRANSLATION = str.maketrans(
    {**dict.fromkeys(COMBINING_MARKS, None), "œ": "oe", "æ": "ae", "ß": "ss"}
)


def normalize_search_text(value: str | None) -> str:
    """Décomposer les accents, plier la casse et retrouver les ligatures usuelles."""
    return normalize("NFKD", value or "").lower().translate(_TRANSLATION)


class SearchText(FunctionElement[str]):
    """Normaliser une colonne avant la recherche, avec une compilation cacheable."""

    type = Text()
    inherit_cache = True


@compiles(SearchText, "postgresql")
def _postgres_search_text(element: SearchText, compiler: SQLCompiler, **kwargs: Any) -> str:
    """Employer les seules fonctions natives de PostgreSQL UTF-8."""
    source = compiler.process(element.clauses, **kwargs)
    marks = compiler.render_literal_value(COMBINING_MARKS, Text())
    return (
        "replace(replace(replace("
        f"translate(lower(normalize(coalesce({source}, ''), NFKD)), {marks}, ''), "
        "'œ', 'oe'), 'æ', 'ae'), 'ß', 'ss')"
    )


@compiles(SearchText, "sqlite")
def _sqlite_search_text(element: SearchText, compiler: SQLCompiler, **kwargs: Any) -> str:
    """Appeler la fonction déterministe installée sur la base de test."""
    return f"crin_search_text({compiler.process(element.clauses, **kwargs)})"
